"""Mapping a verified identity onto a local user row.

The identity provider owns who someone *is*. This module owns the local row that
application data can point a foreign key at, so authorship survives the provider
being swapped and the admin panel can list customers without a network call.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.auth.base import AuthIdentity
from control_plane.db.models import User, Workspace
from control_plane.services.bootstrap import ensure_bootstrap
from core.config.settings import Settings

logger = logging.getLogger(__name__)

#: ``users.name``, ``workspaces.name`` and ``user_profile.display_name``.
NAME_LENGTH = 160
EMAIL_LENGTH = 320


class SignupRefused(RuntimeError):
    """This person has no account and may not make one now. Answered by ``main.py``."""

    def __init__(self, code: str, status: int, detail: str) -> None:
        super().__init__(detail)
        #: For the dashboard: ``signup_closed`` or ``signup_limit``.
        self.code = code
        self.status = status


def _clean(value: str, length: int) -> str:
    """Text from a token as Postgres can store it."""
    return value.replace("\x00", "").strip()[:length].strip()


def _email(identity: AuthIdentity) -> str:
    """Blank if too long: a shortened address is somebody else's."""
    email = identity.email.replace("\x00", "").strip()
    return email if len(email) <= EMAIL_LENGTH else ""


async def resolve_user(session: AsyncSession, identity: AuthIdentity) -> User:
    """Find or create the local row for a verified identity.

    Idempotent under concurrency: two requests carrying a first-time token can
    arrive at once, and the loser of the insert race must read the winner's row
    rather than surface a 500. Same reasoning as contact resolution - a race on
    a natural key is normal traffic, not an error.
    """
    existing = (
        await session.execute(select(User).where(User.external_id == identity.external_id))
    ).scalar_one_or_none()

    if existing is not None:
        _refresh_profile(existing, identity)
        return existing

    user = User(
        external_id=identity.external_id,
        email=_email(identity),
        name=_clean(identity.name, NAME_LENGTH),
    )
    try:
        # A savepoint, so losing the race does not expire what the request has
        # already loaded.
        async with session.begin_nested():
            session.add(user)
    except IntegrityError:
        return (
            await session.execute(select(User).where(User.external_id == identity.external_id))
        ).scalar_one()

    logger.info("user created %s (%s)", identity.external_id, user.id)
    return user


def _refresh_profile(user: User, identity: AuthIdentity) -> None:
    """Keep display details current, without letting a blank claim erase them.

    Clerk omits email and name from session tokens unless the template is
    customised, so an absent claim means "not included in this token", never
    "the user cleared it". Overwriting with an empty string would wipe details on
    the next sign-in.

    ``is_platform_admin`` is deliberately not touched here: it is granted locally
    and must not be settable by anything arriving in a token.
    """
    email, name = _email(identity), _clean(identity.name, NAME_LENGTH)
    if email and email != user.email:
        user.email = email
    if name and name != user.name:
        user.name = name


#: ``workspaces.clerk_org_id`` of a user's one workspace: this prefix plus the
#: verified subject. The product has no organisations (BETA_SCOPE), so any
#: organisation a token names is ignored: two people in the same Clerk
#: organisation are still two strangers here. Cannot collide with a real Clerk
#: organisation id (``org_…``).
PERSONAL_ORG_PREFIX = "user:"


def personal_org_id(external_id: str) -> str:
    return f"{PERSONAL_ORG_PREFIX}{external_id}"


def _workspace_name(identity: AuthIdentity) -> str:
    """A name the customer will recognise on their first screen."""
    suffix = "'s workspace"
    for name in (identity.name, _email(identity).partition("@")[0]):
        if name := _clean(name, NAME_LENGTH - len(suffix)):
            return name + suffix
    return "New workspace"


async def workspace_for_identity(
    session: AsyncSession,
    identity: AuthIdentity,
    user: User,
    *,
    settings: Settings,
    timezone: str | None = None,
) -> Workspace | None:
    """The one workspace of this user, created and filled on first sign-in.

    Returns ``None`` when provisioning is off and there is none. The caller
    refuses the request then; it must never fall back to another workspace.
    Raises :class:`SignupRefused` for a new user while sign-up is closed or full.

    Platform admins are ordinary users here. What they may do across workspaces
    comes from ``/admin`` routes, not from which workspace they land in.
    """
    org_id = personal_org_id(identity.external_id)
    workspace = await _by_org(session, org_id)
    if workspace is None and settings.auto_provision_workspace:
        workspace = await _admit(session, identity, user, org_id, settings)
        if workspace is None:
            workspace = await _provision(session, identity, user, org_id, timezone)
    # A suspended workspace is refused by the caller; do not write to it.
    if workspace is not None and workspace.is_active:
        if workspace.owner_user_id is None:
            # Made before owners were recorded. Its clerk_org_id is this user's
            # verified subject, so it is theirs; the guard relies on the owner.
            workspace.owner_user_id = user.id
            await session.flush()
        if await ensure_bootstrap(session, workspace, user, timezone=timezone):
            # Now, not when the request ends: parallel first requests are
            # waiting on these rows, and the request itself may take a while.
            await session.commit()
    return workspace


#: Advisory lock held from counting the new accounts to committing one more.
_SIGNUP_LOCK = 0x766F7861_0001


async def _admit(
    session: AsyncSession, identity: AuthIdentity, user: User, org_id: str, settings: Settings
) -> Workspace | None:
    """Refuse a new user whom ``SIGNUP_OPEN`` or the daily limit keeps out.

    Returns the user's workspace if a parallel request made it meanwhile.
    """
    if user.is_platform_admin or identity.external_id in settings.signup_allowed_user_list:
        return None
    if not settings.signup_allowed:
        # The id is logged so that the operator can copy it into the setting.
        logger.warning("sign-up refused, closed (SIGNUP_ALLOWED_USERS): %s", identity.external_id)
        raise SignupRefused(
            "signup_closed", 403, "Sign-up is closed for now. Ask the team for an invitation."
        )
    await session.execute(select(func.pg_advisory_xact_lock(_SIGNUP_LOCK)))
    if workspace := await _by_org(session, org_id):
        return workspace
    recent = select(func.count(Workspace.id)).where(
        Workspace.clerk_org_id.startswith(PERSONAL_ORG_PREFIX),
        Workspace.created_at > datetime.now(UTC) - timedelta(days=1),
    )
    if (await session.execute(recent)).scalar_one() >= settings.max_new_workspaces_per_day:
        logger.warning("sign-up refused, MAX_NEW_WORKSPACES_PER_DAY reached: %s", identity.external_id)
        raise SignupRefused(
            "signup_limit", 429, "Too many people signed up today. Please try again tomorrow."
        )
    return None


async def _provision(
    session: AsyncSession,
    identity: AuthIdentity,
    user: User,
    org_id: str,
    timezone: str | None,
) -> Workspace:
    """A new sandbox workspace.

    Two browser tabs finishing sign-in together is normal traffic. The unique
    index on ``clerk_org_id`` makes one of them wait, lose and read the winner.
    """
    workspace = Workspace(
        name=_workspace_name(identity),
        clerk_org_id=org_id,
        owner_user_id=user.id,
        timezone=timezone,
        settings={},
    )
    try:
        async with session.begin_nested():
            session.add(workspace)
    except IntegrityError:
        existing = await _by_org(session, org_id)
        if existing is None:  # pragma: no cover - the index makes this impossible
            raise
        return existing

    logger.info("workspace provisioned %s for user %s", workspace.id, user.id)
    return workspace


async def _by_org(session: AsyncSession, org_id: str) -> Workspace | None:
    return (
        await session.execute(select(Workspace).where(Workspace.clerk_org_id == org_id))
    ).scalar_one_or_none()
