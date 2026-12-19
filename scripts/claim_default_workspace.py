"""Hand the pre-tenancy ``default`` workspace to its owner (ARCHITECTURE §16.3 step 7).

Everything that existed before sign-in lives in ``default``, which no sign-in
leads to. Run this once, after the owner has signed in and before anyone uses
the new version::

    python -m scripts.claim_default_workspace user_2abc...   # Clerk user id

It says whose account that is and asks before it does anything (``--yes`` skips
the question; without a terminal to ask on, it refuses).

In one transaction it deletes the empty workspace that first sign-in created,
links ``default`` to the user, marks it approved and makes the user a platform
admin. It refuses, changing nothing, when that workspace is not empty or when
``default`` already belongs to someone else. Running it twice is harmless.
"""

from __future__ import annotations

import argparse
import asyncio

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import (
    DEFAULT_WORKSPACE_ID,
    Agent,
    Base,
    Call,
    Contact,
    OptionalWorkspaceMixin,
    PhoneNumber,
    ToolPolicy,
    User,
    UserProfile,
    Workspace,
    WorkspaceMixin,
)
from control_plane.db.session import dispose_db, session_scope
from control_plane.services.bootstrap import untouched
from control_plane.services.users import personal_org_id
from control_plane.tenancy import system_scope, with_scope
from core.config.enums import TrustLevel


class ClaimRefused(RuntimeError):
    """The claim would lose or misassign data."""


def _never_signed_in(external_id: str) -> ClaimRefused:
    return ClaimRefused(f"{external_id} has never signed in; sign in to the dashboard once")


async def claim(external_id: str) -> None:
    with system_scope("scripts.claim_default_workspace"):
        async with session_scope() as session:
            await _claim(session, external_id)


async def _claim(session: AsyncSession, external_id: str) -> None:
    user = await _locked(session, User, User.external_id == external_id)
    if user is None:
        raise _never_signed_in(external_id)
    default = await _locked(session, Workspace, Workspace.id == DEFAULT_WORKSPACE_ID)
    if default is None:
        raise ClaimRefused("this database has no 'default' workspace: there is nothing to claim")

    org_id = personal_org_id(external_id)
    if default.clerk_org_id != org_id:
        if default.clerk_org_id or default.owner_user_id:
            raise ClaimRefused(f"'default' already belongs to {default.clerk_org_id}")
        own = await _locked(session, Workspace, Workspace.clerk_org_id == org_id)
        if own is not None:
            await _delete_empty(session, own, user.id)

    default.clerk_org_id = org_id
    default.owner_user_id = user.id
    default.trust_level = TrustLevel.APPROVED
    user.is_platform_admin = True


async def _locked(session: AsyncSession, model: type, condition) -> object | None:  # noqa: ANN001
    return (
        await session.execute(select(model).where(condition).with_for_update())
    ).scalar_one_or_none()


async def _delete_empty(session: AsyncSession, workspace: Workspace, user_id: str) -> None:
    """Delete the workspace sign-in created, if it holds only what sign-in put there."""
    with with_scope(workspace.id, user_id=user_id):
        used = [
            mapper.local_table.name
            for mapper in Base.registry.mappers
            if issubclass(mapper.class_, (WorkspaceMixin, OptionalWorkspaceMixin))
            and mapper.class_ not in (Agent, ToolPolicy, UserProfile)
            and (
                await session.execute(select(func.count()).select_from(mapper.class_))
            ).scalar_one()
        ]
        profile = (await session.execute(select(UserProfile))).scalar_one_or_none()
        if profile is not None and (profile.pin_hash or profile.telegram_chat_id):
            used.append("user_profile")
        if not await untouched(session, profile):
            used.append("agents or tool_policies")
        if used:
            raise ClaimRefused(
                f"your own workspace {workspace.id} is in use ({', '.join(sorted(used))}); "
                "delete that data first, or keep it and do not claim 'default'"
            )
        for model in (UserProfile, ToolPolicy, Agent):
            await session.execute(delete(model))
    await session.delete(workspace)
    # Before 'default' takes over its clerk_org_id, which is unique.
    await session.flush()


async def describe(external_id: str) -> str:
    """Whose account this is, and what claiming would give it."""
    with system_scope("scripts.claim_default_workspace"):
        async with session_scope() as session:
            user = (
                await session.execute(select(User).where(User.external_id == external_id))
            ).scalar_one_or_none()
            if user is None:
                raise _never_signed_in(external_id)
            held = {}
            for model in (Agent, Call, Contact, PhoneNumber):
                count = select(func.count(model.id)).where(
                    model.workspace_id == DEFAULT_WORKSPACE_ID
                )
                held[model.__tablename__] = (await session.execute(count)).scalar_one()
            return (
                f"Account:    {external_id}\n"
                f"Name:       {user.name or '(not given at sign-in)'}\n"
                f"Email:      {user.email or '(not given at sign-in)'}\n"
                f"First seen: {user.created_at:%Y-%m-%d %H:%M} UTC\n"
                "It will own the 'default' workspace ("
                + ", ".join(f"{n} {table}" for table, n in held.items())
                + ") and become a platform admin."
            )


def _confirmed() -> bool:
    try:
        return input("Is this you? Type yes to go on: ").strip().lower() == "yes"
    except EOFError:  # nobody to ask
        return False


async def _run(external_id: str, yes: bool) -> None:
    try:
        print(await describe(external_id))
        if not yes and not _confirmed():
            raise ClaimRefused("not confirmed (use --yes where there is nobody to ask)")
        await claim(external_id)
    finally:
        await dispose_db()


def main() -> None:
    parser = argparse.ArgumentParser(description="Give the 'default' workspace to its owner")
    parser.add_argument("clerk_user_id", help="from the Clerk dashboard, e.g. user_2abc...")
    parser.add_argument("--yes", action="store_true", help="do not ask for confirmation")
    args = parser.parse_args()
    try:
        asyncio.run(_run(args.clerk_user_id, args.yes))
    except ClaimRefused as exc:
        raise SystemExit(f"refused, nothing changed: {exc}") from exc
    print("'default' is yours and approved, and you are a platform admin. Reload the dashboard.")


if __name__ == "__main__":
    main()
