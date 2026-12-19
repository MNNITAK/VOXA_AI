"""Test or set up how a phone number is answered, on the server.

    python -m scripts.inbound_number test +918071582859
    python -m scripts.inbound_number strangers +918071582859 info_agent     # or: reject

``test`` follows an incoming call hop by hop and calls nobody
(scripts/diagnose_inbound.md). ``strangers`` chooses who answers people we do not
know on the shared number.
"""

from __future__ import annotations

import argparse
import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import PhoneNumber
from control_plane.db.session import dispose_db, session_scope
from control_plane.services import selftest
from control_plane.services.telephony import telephony
from control_plane.tenancy import system_scope
from core.config.enums import RoutingStrategy, UnknownCallerPolicy
from core.utils.phone import to_e164


async def _number(session: AsyncSession, raw: str) -> PhoneNumber:
    row = (
        await session.execute(select(PhoneNumber).where(PhoneNumber.e164 == (to_e164(raw) or raw)))
    ).scalar_one_or_none()
    if row is None:
        raise LookupError(f"{raw} is not a number on this platform")
    return row


async def check_hops(raw: str) -> selftest.SelfTest:
    with system_scope("scripts.inbound_number"):
        async with session_scope() as session:
            return await selftest.run(session, await _number(session, raw))


async def set_strangers(raw: str, policy: UnknownCallerPolicy) -> str:
    with system_scope("scripts.inbound_number"):
        async with session_scope() as session:
            number = await _number(session, raw)
            if number.routing_strategy != RoutingStrategy.BY_CALLER_ID:
                raise LookupError(f"{number.e164} is not the shared number; its own agent answers everybody")
            number.unknown_caller_policy = policy
            return number.e164


async def _run(args: argparse.Namespace) -> int:
    try:
        if args.command == "strangers":
            e164 = await set_strangers(args.number, UnknownCallerPolicy(args.policy))
            print(f"{e164}: people we do not know now get: {args.policy}")
            return 0
        report = await check_hops(args.number)
    finally:
        await telephony.aclose()
        await dispose_db()
    for hop in report.hops:
        print(f"{hop.status.upper():8} {hop.name:14} {hop.detail}")
    return 0 if report.ok else 1


def main() -> None:
    parser = argparse.ArgumentParser(description="Test or set up how a phone number is answered")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("test", help="Would a call be answered? Calls nobody").add_argument("number")
    strangers = commands.add_parser("strangers", help="Who answers unknown callers on the shared number")
    strangers.add_argument("number")
    strangers.add_argument("policy", choices=[str(p) for p in UnknownCallerPolicy])
    try:
        raise SystemExit(asyncio.run(_run(parser.parse_args())))
    except LookupError as exc:
        raise SystemExit(f"refused: {exc}") from exc


if __name__ == "__main__":
    main()
