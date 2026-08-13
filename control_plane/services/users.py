"""Mapping a verified identity onto a local user row.

The identity provider owns who someone *is*. This module owns the local row that
application data can point a foreign key at, so authorship survives the provider
being swapped and the admin panel can list customers without a network call.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.auth.base import AuthIdentity
from control_plane.db.models import User, Workspace

logger = logging.getLogger(__name__)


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
        email=identity.email,
        name=identity.name,
    )
    session.add(user)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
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
    if identity.email and identity.email != user.email:
        user.email = identity.email
    if identity.name and identity.name != user.name:
        user.name = identity.name


#: Prefix for the synthetic organisation id given to a user who has none.
#:
#: A one-tap Google sign-in creates no organisation, so ``org_id`` is ``None`` -
#: which A3 refuses, correctly, because it cannot tell which tenant the caller
#: means. Treating that person as the sole member of their own organisation
#: gives them a real tenant key without a schema change, and keeps one code path
#: for both cases.
#:
#: Cannot collide with a real Clerk organisation (those are ``org_…``), and is
#: derived from the *verified* subject, so it is no more forgeable than the
#: token itself. If the user later creates a genuine organisation they get a
#: separate workspace, which is the correct outcome - a personal sandbox and a
#: company account are not the same tenant.
PERSONAL_ORG_PREFIX = "user:"


def personal_org_id(external_id: str) -> str:
    return f"{PERSONAL_ORG_PREFIX}{external_id}"


def _workspace_name(identity: AuthIdentity) -> str:
    """A name the customer will recognise on their first screen."""
    if identity.name.strip():
        return f"{identity.name.strip()}'s workspace"
    local = identity.email.partition("@")[0].strip()
    if local:
        return f"{local}'s workspace"
    return "New workspace"


async def provision_workspace(session: AsyncSession, identity: AuthIdentity) -> Workspace:
    """Create the empty workspace a first-time sign-in lands in.

    This is onboarding, not a relaxation of A3's rule. What that rule forbids is
    falling back to an *existing* workspace holding someone else's data; minting
    a brand-new empty one for a brand-new organisation cannot leak anything,
    because there is nothing in it yet.

    Idempotent under concurrency for the same reason :func:`resolve_user` is -
    two browser tabs finishing sign-in together is normal traffic. The loser of
    the race reads the winner's row, which the unique index on ``clerk_org_id``
    guarantees exists.
    """
    org_id = identity.org_id or personal_org_id(identity.external_id)

    workspace = Workspace(name=_workspace_name(identity), clerk_org_id=org_id)
    session.add(workspace)
    try:
        await session.flush()
    except IntegrityError:
        await session.rollback()
        existing = await workspace_for_org(session, org_id)
        if existing is None:  # pragma: no cover - the index makes this impossible
            raise
        return existing

    logger.info("workspace provisioned %s for org %s", workspace.id, org_id)
    return workspace


async def workspace_for_identity(
    session: AsyncSession, identity: AuthIdentity, *, auto_provision: bool
) -> Workspace | None:
    """The workspace this identity acts in, created on first sign-in if allowed.

    Returns ``None`` when provisioning is off and nothing is mapped - the caller
    decides whether that is a 403, because the answer differs for a customer and
    for platform staff.
    """
    workspace = await workspace_for_org(session, identity.org_id)
    if workspace is not None or not auto_provision:
        return workspace

    # Without this second lookup a user with no provider organisation would be
    # handed a brand-new workspace on *every* sign-in, silently stranding the
    # previous one and everything in it.
    org_id = identity.org_id or personal_org_id(identity.external_id)
    if org_id != identity.org_id:
        existing = await workspace_for_org(session, org_id)
        if existing is not None:
            return existing

    return await provision_workspace(session, identity)


async def workspace_for_org(session: AsyncSession, org_id: str | None) -> Workspace | None:
    """The workspace an identity provider organisation maps to.

    Returns ``None`` when the caller has selected no organisation, or when the
    organisation has no workspace yet - both are real states during onboarding,
    and neither may fall back to a default workspace. Guessing a tenant is how
    one customer ends up reading another's data.
    """
    if not org_id:
        return None
    return (
        await session.execute(select(Workspace).where(Workspace.clerk_org_id == org_id))
    ).scalar_one_or_none()
