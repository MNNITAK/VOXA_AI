"""Would a call to this number be answered? (ARCHITECTURE §10)

Follows the way of an inbound call hop by hop, from the carrier's side inwards, and
reports each. It reads and asks; it never calls anybody and creates nothing. What it
cannot see is the carrier: when every hop is fine and calls still do not arrive, the
fault is there (``scripts/diagnose_inbound.md``).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
from datetime import datetime, timedelta
from typing import Any, Literal

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Call, PhoneNumber, PinAttempt, SystemFlag
from control_plane.services.inbound import check_inbound
from control_plane.services.routing import InboundRejected, UnknownCaller
from control_plane.services.telephony import telephony
from control_plane.tenancy import system_scope
from core.config.enums import CallDirection, RoutingStrategy
from core.config.prompt import AGENT_NAME
from core.utils.clock import system_clock
from core.utils.phone import to_e164

logger = logging.getLogger(__name__)

HEARTBEAT = "worker_heartbeat"
#: Three heartbeats missed.
HEARTBEAT_MAX_AGE = timedelta(seconds=45)
LIVEKIT_S = 8.0

Status = Literal["ok", "warning", "failed", "unknown"]
#: Hops that belong to the platform. A customer can do nothing about them.
PLATFORM_HOPS = ("trunk", "dispatch_rule", "worker", "keypad")


class Hop(BaseModel):
    #: ``number`` → ``trunk`` → ``dispatch_rule`` → ``worker`` → ``agent`` → ``keypad``.
    name: str
    status: Status
    detail: str


class SelfTest(BaseModel):
    e164: str
    #: False when a hop failed. ``unknown`` and ``warning`` do not count as failed.
    ok: bool
    hops: list[Hop]

    def for_customer(self) -> SelfTest:
        """Without what it says about the platform's servers."""
        told = {
            "ok": "Working.", "warning": "Working.", "unknown": "Could not be checked right now.",
            "failed": "Not working. This is on our side; please contact support.",
        }
        hops = [
            hop.model_copy(
                update={"detail": told[hop.status], "status": "ok" if hop.status == "warning" else hop.status}
            )
            if hop.name in PLATFORM_HOPS else hop
            for hop in self.hops
        ]
        return self.model_copy(update={"hops": hops})


async def run(session: AsyncSession, number: PhoneNumber) -> SelfTest:
    e164, shared = number.e164, number.routing_strategy == RoutingStrategy.BY_CALLER_ID
    hops = [_number(number)]
    # LiveKit may take seconds; nobody else should wait for this connection meanwhile.
    await session.commit()
    trunk, rule = await _livekit(e164)
    with system_scope("selftest"):
        hops += [trunk, rule, await _worker(session), await _agent(session, e164)]
        if shared:
            hops.append(await _keypad(session, e164))
    return SelfTest(e164=e164, ok=all(hop.status != "failed" for hop in hops), hops=hops)


def _hop(name: str, status: Status, detail: str) -> Hop:
    return Hop(name=name, status=status, detail=detail)


def _number(number: PhoneNumber) -> Hop:
    if not number.is_active:
        return _hop("number", "failed", "The number is switched off.")
    if not number.inbound_enabled:
        return _hop("number", "failed", "Incoming calls are switched off for this number.")
    return _hop("number", "ok", "The number is active and takes incoming calls.")


# --------------------------------------------------------------------------- #
#  LiveKit
# --------------------------------------------------------------------------- #


async def _livekit(e164: str) -> tuple[Hop, Hop]:
    if not telephony.settings.livekit_configured:
        missing = "LiveKit is not configured on the server."
        return _hop("trunk", "unknown", missing), _hop("dispatch_rule", "unknown", missing)
    try:
        async with asyncio.timeout(LIVEKIT_S):
            found = await telephony.list_inbound()
    except Exception as exc:  # noqa: BLE001 - whatever it is, it belongs in the report
        logger.warning("self-test: LiveKit could not be asked: %s", exc)
        failed = f"LiveKit did not answer ({type(exc).__name__})."
        return _hop("trunk", "unknown", failed), _hop("dispatch_rule", "unknown", failed)
    trunks = [t for t in found["trunks"] if not t["numbers"] or e164 in {to_e164(n) or n for n in t["numbers"]}]
    return _trunk(trunks), _rule(trunks, found["rules"])


def _trunk(trunks: list[dict[str, Any]]) -> Hop:
    if not trunks:
        return _hop(
            "trunk", "failed",
            "No LiveKit inbound trunk accepts this number. Create one: python -m scripts.sip_trunk inbound",
        )
    names = ", ".join(t["id"] for t in trunks)
    if any(not t["auth"] and _open(t["allowed_addresses"]) for t in trunks):
        return _hop(
            "trunk", "warning",
            f"Trunk {names} takes calls from any address on the internet. Restrict it to the carrier's: "
            "docs/TELEPHONY.md, \"Who may send us calls\".",
        )
    return _hop("trunk", "ok", f"Trunk {names} accepts this number.")


def _open(addresses: list[str]) -> bool:
    def everyone(address: str) -> bool:
        try:
            return ipaddress.ip_network(address, strict=False).prefixlen == 0
        except ValueError:
            return False  # a host name

    return not addresses or any(everyone(a) for a in addresses)


def _rule(trunks: list[dict[str, Any]], rules: list[dict[str, Any]]) -> Hop:
    if not trunks:
        return _hop("dispatch_rule", "unknown", "There is no trunk it could apply to.")
    ids = {t["id"] for t in trunks}
    matching = [r for r in rules if not r["trunk_ids"] or ids & set(r["trunk_ids"])]
    if not matching:
        return _hop(
            "dispatch_rule", "failed",
            "No dispatch rule covers the trunk: callers are connected and then dropped. "
            "Create one: python -m scripts.sip_trunk inbound",
        )
    if not any(AGENT_NAME in r["agents"] for r in matching):
        return _hop(
            "dispatch_rule", "failed",
            f"Rule {matching[0]['id']} does not send {AGENT_NAME} into the room: callers hear silence.",
        )
    return _hop("dispatch_rule", "ok", f"Rule {matching[0]['id']} sends {AGENT_NAME} into the room.")


# --------------------------------------------------------------------------- #
#  Our side
# --------------------------------------------------------------------------- #


async def record_heartbeat(session: AsyncSession, *, registered: bool | None, now: datetime) -> None:
    """One row for all workers: what matters is that one of them can take a call."""
    value: dict[str, Any] = {"at": now.isoformat()}
    if registered is not False:
        value["registered_at" if registered else "untold_at"] = now.isoformat()
    stmt = insert(SystemFlag).values(key=HEARTBEAT, value=value, updated_at=now)
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[SystemFlag.key],
            set_={"value": SystemFlag.value.op("||")(stmt.excluded.value), "updated_at": now},
        )
    )


async def _worker(session: AsyncSession) -> Hop:
    value = (
        await session.execute(select(SystemFlag.value).where(SystemFlag.key == HEARTBEAT))
    ).scalar_one_or_none() or {}
    now = system_clock.now()

    def age(key: str) -> timedelta:
        return now - datetime.fromisoformat(value[key]) if key in value else timedelta.max

    if age("registered_at") <= HEARTBEAT_MAX_AGE:
        return _hop("worker", "ok", "A worker is registered with LiveKit.")
    if age("untold_at") <= HEARTBEAT_MAX_AGE:
        return _hop("worker", "unknown", "A worker is running; it cannot tell whether LiveKit has registered it.")
    if age("at") <= HEARTBEAT_MAX_AGE:
        return _hop("worker", "failed", "A worker is running, but it has lost LiveKit. See its log.")
    last = f"The last one was at {value['at']}." if "at" in value else "There has never been one."
    return _hop("worker", "failed", f"No worker has sent a heartbeat for {HEARTBEAT_MAX_AGE.seconds} s. {last}")


async def _agent(session: AsyncSession, e164: str) -> Hop:
    """The same decision a call would get, for a caller nobody knows."""
    try:
        route = await check_inbound(session, dialled=e164)
    except UnknownCaller:
        return _hop("agent", "ok", "Users reach their own assistant. Other callers are refused, as configured.")
    except InboundRejected as exc:
        return _hop("agent", "failed", str(exc))
    return _hop(
        "agent", "ok",
        "Users reach their own assistant, other callers the Voxa info agent."
        if route.kind == "info" else "Users reach their own assistant, other callers the open agent for now."
        if route.kind == "open" else "The agent of this number is ready to answer.",
    )


async def _keypad(session: AsyncSession, e164: str) -> Hop:
    """The PIN needs the carrier to pass key presses on. Only a real call can show that."""
    last = (
        await session.execute(
            select(func.max(PinAttempt.at))
            .join(Call, Call.id == PinAttempt.call_id)
            .where(
                Call.direction == CallDirection.INBOUND, Call.call_metadata["dialled_number"].as_string() == e164
            )
        )
    ).scalar_one_or_none()
    if last is None:
        return _hop(
            "keypad", "unknown",
            "No PIN has ever arrived through this number. Call it from a verified phone and enter yours.",
        )
    return _hop("keypad", "ok", f"Key presses arrive; the last PIN came at {last.isoformat()}.")


__all__ = ["Hop", "SelfTest", "record_heartbeat", "run"]
