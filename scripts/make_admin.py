"""Grant or revoke platform admin for someone who has already signed in.

    python -m scripts.make_admin user_2abc...            # Clerk user id
    python -m scripts.make_admin user_2abc... --revoke

An admin keeps their own workspace and gains the ``/admin`` routes: provider
keys, phone numbers, approvals. Takes effect on their next request.
"""

from __future__ import annotations

import argparse
import asyncio

from sqlalchemy import select

from control_plane.db.models import User
from control_plane.db.session import dispose_db, session_scope
from control_plane.tenancy import system_scope


async def set_admin(external_id: str, *, admin: bool = True) -> str:
    """Set the flag and return who it was set on. Raises LookupError if unknown."""
    with system_scope("scripts.make_admin"):
        async with session_scope() as session:
            user = (
                await session.execute(
                    select(User).where(User.external_id == external_id).with_for_update()
                )
            ).scalar_one_or_none()
            if user is None:
                raise LookupError(f"{external_id} has never signed in")
            user.is_platform_admin = admin
            return user.email or user.name or external_id


async def _run(external_id: str, admin: bool) -> str:
    try:
        return await set_admin(external_id, admin=admin)
    finally:
        await dispose_db()


def main() -> None:
    parser = argparse.ArgumentParser(description="Grant or revoke platform admin")
    parser.add_argument("clerk_user_id", help="from the Clerk dashboard, e.g. user_2abc...")
    parser.add_argument("--revoke", action="store_true")
    args = parser.parse_args()
    try:
        who = asyncio.run(_run(args.clerk_user_id, not args.revoke))
    except LookupError as exc:
        raise SystemExit(f"refused: {exc}. Sign in to the dashboard once, then retry.") from exc
    print(f"{who} is {'no longer' if args.revoke else 'now'} a platform admin")


if __name__ == "__main__":
    main()
