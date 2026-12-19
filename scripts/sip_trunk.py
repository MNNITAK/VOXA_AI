"""SIP trunk management.

Replaces the previous ``create_trunk.py`` / ``setup_trunk.py`` /
``list_trunks.py`` trio, which were three near-identical scripts hardcoded to
one carrier's environment variable names. This one is carrier-agnostic and
reads its configuration from the standard ``SIP_*`` settings.

Usage::

    python -m scripts.sip_trunk list
    python -m scripts.sip_trunk create --name "" --address sip.carrier.com \\
        --username USER --password PASS --number +14155551234
    python -m scripts.sip_trunk update --trunk-id ST_xxx --number +14155551234
    python -m scripts.sip_trunk delete --trunk-id ST_xxx
    python -m scripts.sip_trunk inbound-status
    python -m scripts.sip_trunk inbound-allow --trunk-id ST_xxx --addresses 203.0.113.0/24
"""

from __future__ import annotations

import argparse
import asyncio
import sys

from core.config.settings import get_settings
from core.utils.logging import configure_logging


def _client():
    from livekit import api

    settings = get_settings()
    if not settings.livekit_configured:
        raise SystemExit(
            "LiveKit is not configured. Set LIVEKIT_URL, LIVEKIT_API_KEY and "
            "LIVEKIT_API_SECRET in .env first."
        )
    return api.LiveKitAPI(
        url=settings.livekit_url,
        api_key=settings.livekit_api_key,
        api_secret=settings.livekit_api_secret,
    )

async def list_trunks() -> None:
    from livekit import api

    lk = _client()
    try:
        outbound = await lk.sip.list_sip_outbound_trunk(api.ListSIPOutboundTrunkRequest())
        inbound = await lk.sip.list_sip_inbound_trunk(api.ListSIPInboundTrunkRequest())

        if not outbound.items and not inbound.items:
            print("No SIP trunks found. Create one with: python -m scripts.sip_trunk create --help")
            return

        if outbound.items:
            print(f"\nOutbound trunks ({len(outbound.items)}):")
            for trunk in outbound.items:
                print(f"  {trunk.sip_trunk_id}")
                print(f"    name      {trunk.name}")
                print(f"    address   {trunk.address}")
                print(f"    numbers   {', '.join(trunk.numbers) or '(none)'}")
            print("\nSet SIP_TRUNK_ID in .env to the id you want to dial from.")

        if inbound.items:
            print(f"\nInbound trunks ({len(inbound.items)}):")
            for trunk in inbound.items:
                print(f"  {trunk.sip_trunk_id}  {trunk.name}  {', '.join(trunk.numbers)}")
    finally:
        await lk.aclose()


async def create_trunk(args: argparse.Namespace) -> None:
    from livekit import api
    from livekit.protocol.sip import CreateSIPOutboundTrunkRequest, SIPOutboundTrunkInfo

    lk = _client()
    try:
        trunk = await lk.sip.create_sip_outbound_trunk(
            CreateSIPOutboundTrunkRequest(
                trunk=SIPOutboundTrunkInfo(
                    name=args.name,
                    address=args.address,
                    numbers=[args.number],
                    auth_username=args.username,
                    auth_password=args.password,
                )
            )
        )
        print(f"Created outbound trunk: {trunk.sip_trunk_id}")
        print(f"\nAdd this to your .env:\n  SIP_TRUNK_ID={trunk.sip_trunk_id}")
    finally:
        await lk.aclose()


async def update_trunk(args: argparse.Namespace) -> None:
    from livekit import api
    from livekit.protocol.sip import SIPOutboundTrunkUpdate, UpdateSIPOutboundTrunkRequest

    settings = get_settings()
    trunk_id = args.trunk_id or settings.sip_trunk_id
    if not trunk_id:
        raise SystemExit("Pass --trunk-id, or set SIP_TRUNK_ID in .env.")

    update = SIPOutboundTrunkUpdate()
    if args.address:
        update.address = args.address
    if args.username:
        update.auth_username = args.username
    if args.password:
        update.auth_password = args.password
    if args.number:
        from livekit.protocol.models import ListUpdate

        update.numbers.CopyFrom(ListUpdate(set=[args.number]))

    lk = _client()
    try:
        trunk = await lk.sip.update_sip_outbound_trunk(
            UpdateSIPOutboundTrunkRequest(sip_trunk_id=trunk_id, update=update)
        )
        print(f"Updated {trunk.sip_trunk_id} — address={trunk.address} numbers={list(trunk.numbers)}")
    finally:
        await lk.aclose()


async def delete_trunk(args: argparse.Namespace) -> None:
    from livekit import api

    lk = _client()
    try:
        await lk.sip.delete_sip_trunk(api.DeleteSIPTrunkRequest(sip_trunk_id=args.trunk_id))
        print(f"Deleted {args.trunk_id}")
    finally:
        await lk.aclose()


async def create_inbound(args: argparse.Namespace) -> None:
    """Provision inbound: a trunk to receive calls and a rule to route them.

    Both are needed. A trunk with no dispatch rule accepts the call and then
    drops it, which presents as the caller hearing one ring and then silence -
    the single most confusing inbound failure to diagnose.
    """
    from control_plane.services.telephony import telephony

    numbers = [n.strip() for n in args.numbers.split(",") if n.strip()]
    if not numbers:
        raise SystemExit("Pass at least one number to --numbers.")

    allowed = [a.strip() for a in (args.allowed_addresses or "").split(",") if a.strip()]
    if not allowed:
        print(
            "WARNING: no --allowed-addresses given, so this trunk accepts SIP from\n"
            "         anywhere. Restrict it to your carrier's signalling IPs before\n"
            "         going live, or you are paying for anyone who finds it.\n"
        )

    trunk_id = await telephony.create_inbound_trunk(
        name=args.name,
        numbers=numbers,
        allowed_addresses=allowed,
        auth_username=args.username,
        auth_password=args.password,
    )
    rule_id = await telephony.create_dispatch_rule(
        trunk_ids=[trunk_id], room_prefix=args.room_prefix
    )
    await telephony.aclose()

    print(f"\nInbound trunk:  {trunk_id}")
    print(f"Dispatch rule:  {rule_id}")
    print(f"Numbers:        {', '.join(numbers)}")
    print(
        "\nNext: register each number in the dashboard under Numbers and point it\n"
        "at an agent. Until you do, inbound calls are refused - answering with an\n"
        "arbitrary agent would be worse than not answering."
    )


async def allow_addresses(args: argparse.Namespace) -> None:
    """Who may send calls to a trunk. Replaces the whole list."""
    import ipaddress

    from control_plane.services.telephony import telephony

    addresses = [a.strip() for a in args.addresses.split(",") if a.strip()]
    if not addresses:
        raise SystemExit("Pass at least one address. An empty list would let everybody in.")
    for address in addresses:
        try:
            network = ipaddress.ip_network(address, strict=False)
        except ValueError:
            raise SystemExit(f"{address!r} is not an IP address or a range like 203.0.113.0/24.") from None
        if network.prefixlen == 0:
            raise SystemExit(f"{address} is every address there is.")
    try:
        now = await telephony.allow_addresses(args.trunk_id, addresses)
    finally:
        await telephony.aclose()
    print(f"{args.trunk_id} now only takes calls from: {', '.join(now)}")
    print("Call the number at once. If it no longer rings, an address is missing: see scripts/diagnose_inbound.md.")


async def show_inbound() -> None:
    from control_plane.services.telephony import telephony

    status = await telephony.list_inbound()
    await telephony.aclose()

    if not status["trunks"]:
        print("No inbound trunks. Create one with: python -m scripts.sip_trunk inbound --help")
        return

    print(f"Inbound trunks ({len(status['trunks'])}):")
    for trunk in status["trunks"]:
        print(f"  {trunk['id']}  {trunk['name']}  {', '.join(trunk['numbers']) or '(any)'}")
        print(f"    allowed from  {', '.join(trunk['allowed_addresses']) or 'ANYWHERE - restrict it'}")

    print(f"\nDispatch rules ({len(status['rules'])}):")
    for rule in status["rules"] or []:
        print(f"  {rule['id']}  {rule['name']}  trunks={', '.join(rule['trunk_ids']) or 'all'}")
        print(f"    sends in      {', '.join(rule['agents']) or 'NOBODY - callers hear silence'}")
    if not status["rules"]:
        print("  (none) - inbound calls will connect and then be dropped.")


def main() -> None:
    configure_logging(level="INFO")

    parser = argparse.ArgumentParser(description="Manage LiveKit SIP trunks")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("list", help="List configured trunks")

    create = sub.add_parser("create", help="Create an outbound trunk")
    create.add_argument("--name", default="Outbound Trunk")
    create.add_argument("--address", required=True, help="Carrier SIP host, e.g. sip.carrier.com")
    create.add_argument("--username", required=True)
    create.add_argument("--password", required=True)
    create.add_argument("--number", required=True, help="Caller ID in E.164 format")

    update = sub.add_parser("update", help="Update an existing trunk")
    update.add_argument("--trunk-id")
    update.add_argument("--address")
    update.add_argument("--username")
    update.add_argument("--password")
    update.add_argument("--number")

    delete = sub.add_parser("delete", help="Delete a trunk")
    delete.add_argument("--trunk-id", required=True)

    inbound = sub.add_parser("inbound", help="Provision inbound (trunk + dispatch rule)")
    inbound.add_argument("--name", default="Inbound Trunk")
    inbound.add_argument(
        "--numbers", required=True, help="Comma-separated DIDs in E.164, e.g. +14155550111"
    )
    inbound.add_argument(
        "--allowed-addresses",
        help="Comma-separated carrier signalling IPs/CIDRs. Strongly recommended.",
    )
    inbound.add_argument("--username", help="Only if your carrier authenticates inbound")
    inbound.add_argument("--password")
    inbound.add_argument("--room-prefix", default="inbound")

    allow = sub.add_parser("inbound-allow", help="Restrict an inbound trunk to the carrier's addresses")
    allow.add_argument("--trunk-id", required=True)
    allow.add_argument("--addresses", required=True, help="Comma-separated IPs or ranges, e.g. 203.0.113.0/24")

    sub.add_parser("inbound-status", help="Show inbound trunks and dispatch rules")

    args = parser.parse_args()

    handlers = {
        "list": lambda: list_trunks(),
        "create": lambda: create_trunk(args),
        "update": lambda: update_trunk(args),
        "delete": lambda: delete_trunk(args),
        "inbound": lambda: create_inbound(args),
        "inbound-allow": lambda: allow_addresses(args),
        "inbound-status": lambda: show_inbound(),
    }

    try:
        asyncio.run(handlers[args.command]())
    except KeyboardInterrupt:
        sys.exit(130)


if __name__ == "__main__":
    main()
