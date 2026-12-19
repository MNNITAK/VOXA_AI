"""Every way the scheduler comes to dial, through the real compliance gate.

``test_scheduler.py`` opens the gate to test the scheduling; nothing is patched here
but the phone, so a path around the gate would ring in the refusals below.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import select

from control_plane.compliance import gate
from control_plane.compliance.gate import ReasonCode as R
from control_plane.db.models import BriefAttempt, Call, CallBrief, ComplianceAudit, PlatformDnc, SystemFlag
from control_plane.db.session import session_scope
from control_plane.scheduler import dialer
from control_plane.scheduler.dialer import Dialer, fire_now
from control_plane.scheduler.recurrence import materialise_once
from control_plane.sim import Dial, Outcome, fake_telephony
from core.briefs.schedule import next_occurrence
from core.config.settings import get_settings
from core.utils.clock import FakeClock
from tests.calls import park_other_dials
from tests.compliance_world import NOW, clean_slate, make_world, number, roomy
from tests.db import system_session
from tests.gate import dnd_list_exists

IST = "Asia/Kolkata"
PATHS = ["brief", "retry", "recurrence", "congestion"]


@pytest.fixture(autouse=True)
async def _ready(monkeypatch):
    await clean_slate()
    await park_other_dials()
    await dnd_list_exists()
    roomy(monkeypatch)
    assert dialer.can_dial is gate.can_dial


@pytest.fixture
async def world():
    return await make_world()


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOW)


async def make_brief(world, phone: str, *, kind: str = "followup", rule: str | None = None, **values) -> str:
    own = kind == "wakeup"
    schedule = {"timezone": IST} | ({"recurrence": rule} if rule else {})
    async with system_session() as session:
        brief = CallBrief(
            workspace_id=world.workspace_id, user_id=world.user_id, agent_id=world.agent_id, kind=kind,
            status="scheduled", target_phone=phone, requested_purpose="personal_self" if own else "service",
            tz=IST, run_at=NOW, next_attempt_at=next_occurrence(rule, start=NOW, tz=IST) if rule else NOW,
            recurrence=rule, is_series=bool(rule), updated_at=NOW - timedelta(seconds=1),
            spec={
                "kind": kind, "target": {"phone": phone, "name": "Meera"}, "objective": "Ask about the order.",
                "constraints": {"disclose_ai": not own}, "schedule": schedule,
            },
            **values,
        )
        session.add(brief)
    return brief.id


async def latest(brief_id: str) -> CallBrief:
    """The brief, or the last occurrence of a series."""
    async with system_session() as session:
        found = await session.execute(
            select(CallBrief).where(CallBrief.parent_brief_id == brief_id).order_by(CallBrief.run_at.desc()).limit(1)
        )
        return found.scalar_one_or_none() or await session.get(CallBrief, brief_id)


async def verdicts(world) -> list[str]:
    async with system_session() as session:
        found = await session.execute(
            select(ComplianceAudit.verdict)
            .where(ComplianceAudit.workspace_id == world.workspace_id, ComplianceAudit.kind == "dial")
            .order_by(ComplianceAudit.occurred_at, ComplianceAudit.id)
        )
        return list(found.scalars())


async def opt_out(phone: str) -> None:
    async with system_session() as session:
        session.add(PlatformDnc(phone=phone, source="opt_out_confirmed"))


async def flag(key: str, value) -> None:
    async with system_session() as session:
        await session.merge(SystemFlag(key=key, value=value))


async def until_the_last_dial(path: str, world, clock: FakeClock, fake) -> tuple[str, str]:
    """Bring ``path`` to where one more dial is due. Returns the brief and the phone."""
    phone = world.own_phone if path == "congestion" else number()
    if path == "recurrence":
        brief_id = await make_brief(world, phone, rule="FREQ=DAILY")
        await materialise_once(clock=clock)
    else:
        brief_id = await make_brief(
            world, phone, kind="wakeup" if path == "congestion" else "followup", retry_max=2
        )
    if path in ("retry", "congestion"):
        fake.default = Dial(Outcome.NO_ANSWER if path == "retry" else Outcome.PROVIDER_ERROR, ring_s=0)
        await Dialer(clock=clock).drain()
        assert len(fake.sip_requests) == 1
        fake.default = Dial()
    brief = await latest(brief_id)
    assert brief.status == "scheduled", brief.failure_reason
    clock.set(max(clock.now(), brief.next_attempt_at))
    return brief_id, phone


@pytest.mark.parametrize("path", PATHS)
async def test_the_gate_allows_every_dial(world, clock, path):
    with fake_telephony(clock=clock) as fake:
        brief_id, phone = await until_the_last_dial(path, world, clock, fake)
        before = len(fake.sip_requests)
        await Dialer(clock=clock).drain()
        assert fake.sip_requests[before:] == [phone]
    assert await verdicts(world) == ["allow"] * (before + 1)
    brief = await latest(brief_id)
    async with system_session() as session:
        found = await session.execute(select(BriefAttempt).where(BriefAttempt.brief_id == brief.id))
        attempts = list(found.scalars())
        assert len(attempts) == before + 1 and all(a.audit_id and a.permit_nonce for a in attempts)
        call = await session.get(Call, attempts[-1].call_id)
        plan = call.call_metadata["plan"]
    own = path == "congestion"
    assert plan["caller_id_e164"] == (get_settings().shared_did if own else world.did)
    assert plan["purpose"] == ("personal_self" if own else "service")


@pytest.mark.parametrize("path", PATHS)
async def test_an_opt_out_ends_every_path_for_good(world, clock, path):
    with fake_telephony(clock=clock) as fake:
        brief_id, phone = await until_the_last_dial(path, world, clock, fake)
        before = len(fake.sip_requests)
        await opt_out(phone)
        for _ in range(3):
            await Dialer(clock=clock).drain()
            clock.advance(3600)
        assert len(fake.sip_requests) == before
    brief = await latest(brief_id)
    assert (brief.status, brief.failure_reason, brief.next_attempt_at) == ("failed", R.ON_DNC, None)
    assert (await verdicts(world)).count("block") == 1, "asked once, and never again"


@pytest.mark.parametrize("path", PATHS)
async def test_the_kill_switch_stops_every_path(world, clock, path):
    """Other people's calls wait until it is off; a wake-up fails while that can still be told."""
    with fake_telephony(clock=clock) as fake:
        brief_id, phone = await until_the_last_dial(path, world, clock, fake)
        before = len(fake.sip_requests)
        await flag("dialing_paused", {"paused": True})
        await Dialer(clock=clock).drain()
        assert len(fake.sip_requests) == before
        brief = await latest(brief_id)
        if path == "congestion":
            assert (brief.status, brief.failure_reason) == ("failed", R.DIALING_PAUSED)
            return
        assert brief.status == "scheduled" and brief.next_attempt_at == clock.now() + gate.PAUSED_RETRY
        await flag("dialing_paused", {"paused": False})
        clock.set(brief.next_attempt_at)
        await Dialer(clock=clock).drain()
        assert fake.sip_requests[before:] == [phone]


@pytest.mark.parametrize("limit", ["hours", "budget"])
async def test_a_limit_or_quiet_hours_only_put_a_call_off(world, clock, limit):
    phone = number()
    if limit == "hours":
        clock.advance(10 * 3600)  # 21:30 in India
        opens = NOW + timedelta(hours=21, minutes=30)
    else:
        await flag("pools", {"approved": 0})
        opens = NOW + timedelta(hours=12, minutes=30)  # midnight, when budgets start again
    brief_id = await make_brief(world, phone)
    async with system_session() as session:
        (await session.get(CallBrief, brief_id)).next_attempt_at = clock.now()
    with fake_telephony(clock=clock) as fake:
        await Dialer(clock=clock).drain()
        brief = await latest(brief_id)
        assert (brief.status, brief.next_attempt_at, brief.attempts_made) == ("scheduled", opens, 0)
        await flag("pools", {})
        for _ in range(2):  # midnight is outside calling hours
            clock.set(max(clock.now(), (await latest(brief_id)).next_attempt_at or clock.now()))
            await Dialer(clock=clock).drain()
        assert fake.sip_requests == [phone]
    nine = NOW + timedelta(hours=21, minutes=30)
    assert timedelta(0) <= clock.now() - nine < timedelta(minutes=1)


@pytest.mark.parametrize("flags,code", [
    ({"pools": {"approved": 0}}, R.GLOBAL_POOL_EXHAUSTED), ({"dialing_paused": {"paused": True}}, R.DIALING_PAUSED),
])
async def test_a_limit_that_never_passes_does_not_put_a_call_off_for_ever(
    world, clock, monkeypatch, flags, code
):
    monkeypatch.setattr(gate, "PAUSED_RETRY", timedelta(hours=6))  # or this takes a minute
    for key, value in flags.items():
        await flag(key, value)
    brief_id = await make_brief(world, number())
    asked = 0
    with fake_telephony(clock=clock) as fake:
        while (brief := await latest(brief_id)).status == "scheduled":
            assert brief.next_attempt_at - clock.now() <= timedelta(days=1)
            clock.set(max(clock.now(), brief.next_attempt_at))
            await Dialer(clock=clock).drain()
            asked += 1
            assert asked < 50, "an endless loop"
        assert fake.sip_requests == []
    assert (brief.status, brief.failure_reason) == ("failed", code)
    assert timedelta(days=7) < clock.now() - NOW < timedelta(days=10)


async def test_run_now_asks_the_gate_too(world, clock):
    phone = number()
    brief_id = await make_brief(world, phone)
    await opt_out(phone)
    with fake_telephony(clock=clock) as fake, world.scope():
        claim = await fire_now(brief_id, clock=clock)
        assert (claim.status, claim.reasons) == ("failed", (R.ON_DNC,)) and fake.sip_requests == []
        async with session_scope() as session:
            assert (await session.get(CallBrief, brief_id)).status == "failed"
