"""What the beta can cost at most, with its default limits (ARCHITECTURE §6.7).

Anyone with a Google account may sign up, and the phone balance is about Rs 475.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta
from types import SimpleNamespace

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest  # noqa: E402
from pydantic import ValidationError  # noqa: E402
from sqlalchemy import delete, func, select  # noqa: E402

from control_plane.briefs import lifecycle  # noqa: E402
from control_plane.compliance import costguard  # noqa: E402
from control_plane.compliance.gate import ReasonCode as R  # noqa: E402
from control_plane.db.models import (  # noqa: E402
    BriefAttempt, Call, ComplianceAudit, Event, PhoneNumber, SystemFlag, UsageLedger, UserPhone, Workspace,
)
from control_plane.db.session import session_scope  # noqa: E402
from control_plane.metering import brakes, pools, probes  # noqa: E402
from control_plane.metering.llm import MeteredLLM  # noqa: E402
from control_plane.metering.pools import BudgetExceeded  # noqa: E402
from control_plane.scheduler import loop, reconciler  # noqa: E402
from control_plane.scheduler.journal import DatabaseJournal  # noqa: E402
from control_plane.scheduler.reconciler import reconcile_once  # noqa: E402
from control_plane.services import calls as call_service  # noqa: E402
from control_plane.services import inbound  # noqa: E402
from control_plane.services.telephony import DialAborted, place_call, telephony  # noqa: E402
from control_plane.sim import fake_telephony  # noqa: E402
from control_plane.tenancy import system_scope  # noqa: E402
from control_plane.tenancy.scope import require_tenant_scope  # noqa: E402
from core.briefs.contract import AttemptState  # noqa: E402
from core.briefs.plan import CallPlan  # noqa: E402
from core.config.enums import FinalSource, Modality, UsagePool  # noqa: E402
from core.config.schemas import ProviderLink  # noqa: E402
from core.config.settings import Settings, get_settings  # noqa: E402
from core.utils.clock import FakeClock  # noqa: E402
from tests.compliance_world import NOW, SHARED_DID, clean_slate, make_world, number  # noqa: E402
from tests.db import system_session  # noqa: E402

LIMITS = {
    "pool_self_usd": 0.60, "pool_sandbox_usd": 0.30, "pool_approved_usd": 0.0, "pool_platform_usd": 0.20,
    "lifetime_cap_usd": 4.50, "global_hourly_spike_usd": 0.75, "global_daily_calls": 40, "max_call_seconds": 300,
    "max_concurrent_calls": 5, "self_daily_usd": 0.15, "transfers_enabled": False,
    "verify_per_target_weekly": 3, "verify_per_ws_weekly": 5,
}


def test_the_defaults_fit_the_balance():
    fields = Settings.model_fields
    assert {name: fields[name].default for name in LIMITS} == LIMITS


@pytest.fixture(autouse=True)
async def _slate(monkeypatch):
    """The defaults, whatever this machine's environment says."""
    await clean_slate()
    for name, value in {**LIMITS, "shared_did": SHARED_DID}.items():
        monkeypatch.setattr(get_settings(), name, value)
    yield
    await clean_slate()


@pytest.fixture
async def sandbox():
    return await make_world(trust="sandbox", did=False)


async def flag(key: str, value) -> None:
    async with system_session() as session:
        await session.merge(SystemFlag(key=key, value=value))


async def spent(usd: float, *, days_ago: int = 0, pool: str = "platform") -> None:
    at = NOW - timedelta(days=days_ago, hours=2)
    async with system_session() as session:
        session.add(
            UsageLedger(
                workspace_id="platform", day=at.date(), source_kind="llm", source_id=str(uuid.uuid4()),
                category="usd", pool=pool, amount=usd, updated_at=at,
            )
        )


async def ledger(*, usd_of: str | None = None, category: str = "usd") -> float:
    stmt = select(func.coalesce(func.sum(UsageLedger.amount), 0)).where(UsageLedger.category == category)
    if usd_of:
        stmt = stmt.where(UsageLedger.source_id == usd_of)
    async with system_session() as session:
        return float((await session.execute(stmt)).scalar_one())


async def web(world, *, seconds: int = 900, now: datetime = NOW) -> costguard.Admission:
    with world.scope():
        async with session_scope() as session:
            return await costguard.admit(
                session, call_id=str(uuid.uuid4()), direction="web", seconds=seconds, now=now
            )


async def audits(world, kind: str) -> list[ComplianceAudit]:
    async with system_session() as session:
        stmt = select(ComplianceAudit).where(
            ComplianceAudit.workspace_id == world.workspace_id, ComplianceAudit.kind == kind
        )
        return list((await session.execute(stmt)).scalars())


# --------------------------------------------------------------------------- #
#  The most it can cost
# --------------------------------------------------------------------------- #


async def test_the_worst_hour_and_the_worst_day():
    """New accounts without end, each using all it may; midnight falls into the hour."""
    async def burst(at: datetime) -> None:
        for _ in range(8):
            world = await make_world(trust="sandbox", did=False)
            for _ in range(2):
                await world.ask(world.own_phone, now=at, state=AttemptState.ENDED)
                await web(world, now=at)

    late = NOW.replace(hour=18, minute=0)  # 23:30 in India
    await burst(late)
    first_day = await ledger()
    assert first_day <= 0.90 + 1e-6, "the pools for calls to oneself and for browser calls"
    await burst(late + timedelta(minutes=45))
    assert await ledger() <= 0.75 + 0.15 + 1e-6, "the breaker stops within one call of its limit"
    async with system_session() as session:
        assert await brakes.dialing_paused(session)


async def test_the_lifetime_budget_ends_everything_until_an_admin_raises_it(sandbox):
    for days in (90, 40, 2):
        await spent(1.495, days_ago=days)
    assert (await sandbox.ask(sandbox.own_phone)).reasons == (R.GLOBAL_POOL_EXHAUSTED,)
    assert (await web(sandbox)).reason == "GLOBAL_POOL_EXHAUSTED"
    with sandbox.scope(), pytest.raises(BudgetExceeded, match="GLOBAL_POOL"):
        await _llm().generate([{"role": "user", "content": "x" * 900_000}], max_tokens=50_000)
    await flag(pools.LIFETIME_FLAG, 9.0)
    assert (await sandbox.ask(sandbox.own_phone)).allowed
    await flag(pools.LIFETIME_FLAG, "lots")
    assert (await web(sandbox)).reason == "GATE_ERROR"


async def test_operators_are_warned_once_at_half_and_at_80_percent():
    async with system_session() as session:
        await session.execute(
            delete(Event).where(Event.type == "system.budget_warning").execution_options(synchronize_session=False)
        )

    async def warnings() -> list[int]:
        async with system_session() as session:
            found = await session.execute(
                select(Event.payload).where(Event.type == "system.budget_warning").order_by(Event.id)
            )
            return [payload["percent"] for payload in found.scalars()]

    async def call() -> None:
        world = await make_world(trust="sandbox", did=False)
        assert (await world.ask(world.own_phone, state=AttemptState.ENDED, max_duration_s=60)).allowed

    await spent(2.10, days_ago=3)
    await call()
    assert await warnings() == []
    await spent(0.13, days_ago=3)
    await call()
    await call()
    assert await warnings() == [50]
    await spent(1.40, days_ago=3)
    await call()
    await call()
    assert await warnings() == [50, 80]
    await flag(pools.LIFETIME_FLAG, 7.0)
    await call()
    assert await warnings() == [50, 80, 50], "a raised cap warns afresh"


async def test_a_rate_of_zero_does_not_lift_the_budgets(sandbox, monkeypatch):
    for rate in (0, -1, float("nan"), float("inf")):
        with pytest.raises(ValidationError):
            Settings(call_cost_per_minute_usd=rate)
    monkeypatch.setattr(get_settings(), "call_cost_per_minute_usd", 0)
    assert (await sandbox.ask(sandbox.own_phone)).reasons == (R.GATE_ERROR,)
    assert (await web(sandbox)).reason == "GATE_ERROR"


async def test_an_approved_workspace_calls_nobody_until_its_pool_is_opened():
    approved = await make_world()
    assert (await approved.ask()).reasons == (R.GLOBAL_POOL_EXHAUSTED,)
    await flag("pools", {"approved": 1.0})
    decision = await approved.ask()
    assert decision.allowed and decision.max_duration_s == 300


# --------------------------------------------------------------------------- #
#  Kill switch and breaker, for everything that costs money
# --------------------------------------------------------------------------- #


def _llm() -> MeteredLLM:
    return MeteredLLM(require_tenant_scope(), UsagePool.SANDBOX, clock=FakeClock(NOW))


@pytest.mark.parametrize("how", ["paused", "spike"])
async def test_nothing_is_spent_while_paused(sandbox, how):
    if how == "paused":
        await flag("dialing_paused", {"paused": True})
    else:
        async with system_session() as session:
            session.add(
                UsageLedger(
                    workspace_id="platform", day=NOW.date(), source_kind="llm", source_id=str(uuid.uuid4()),
                    category="usd", pool="platform", amount=0.76, updated_at=NOW,
                )
            )
    before = await ledger()
    with sandbox.scope(), pytest.raises(BudgetExceeded, match="DIALING_PAUSED"):
        await _llm().generate([{"role": "user", "content": "Hi"}], max_tokens=5)
    async with system_session() as session:
        assert await brakes.dialing_paused(session), "a tripped breaker stays tripped although this raised"
    assert (await web(sandbox)).reason == "DIALING_PAUSED"
    (audit,) = await audits(sandbox, "web")
    assert (audit.verdict, audit.reason_codes) == ("block", ["DIALING_PAUSED"])
    assert await ledger() == before


async def test_a_provider_test_is_booked_and_can_be_refused(monkeypatch):
    asked = []

    class Stream:
        async def stop_stream(self):
            pass

    class Stt:
        def __init__(self, **_):
            pass

        async def start_stream(self, **_):
            asked.append("stt")
            return Stream()

        async def aclose(self):
            pass

    monkeypatch.setattr(probes.registry, "get_class", lambda *_: Stt)

    async def probe():
        link = ProviderLink(provider="deepgram", model="m")
        return await probes.try_link(Modality.STT, link, "key", {}, sample="", language=None)

    assert (await probe())["ok"] and await ledger() == probes.PROBE_USD
    await flag("pools", {"platform": 0.003})
    refused = await probe()
    assert not refused["ok"] and "GLOBAL_POOL_EXHAUSTED" in refused["error"]
    await flag("dialing_paused", {"paused": True})
    assert "DIALING_PAUSED" in (await probe())["error"]
    assert await probes.check_credential("deepgram", "key", {}) == (
        False, "DIALING_PAUSED: the provider was not asked",
    )
    assert asked == ["stt"] and await ledger() == probes.PROBE_USD


# --------------------------------------------------------------------------- #
#  Browser calls
# --------------------------------------------------------------------------- #


@pytest.fixture
def livekit(monkeypatch):
    """Rooms that open after ``state.wait``, or not at all."""
    state = SimpleNamespace(opening=asyncio.Event(), go=asyncio.Event(), error=None, rooms=[])
    state.go.set()

    async def create(call_id):
        state.opening.set()
        await state.go.wait()
        if state.error:
            raise state.error
        state.rooms.append(call_id)

    async def token(*_):
        return "t"

    monkeypatch.setattr(telephony, "create_web_room", create)
    monkeypatch.setattr(telephony, "access_token", token)
    return state


async def start_web(world):
    with world.scope():
        async with session_scope() as session:
            return await call_service.start_web_call(session, agent_id=world.agent_id)


async def test_a_slow_livekit_holds_nobody_up(sandbox, livekit):
    """The lock that every dial waits for is free again before LiveKit is asked."""
    livekit.go.clear()
    starting = asyncio.create_task(start_web(sandbox))
    await asyncio.wait_for(livekit.opening.wait(), 5)
    other = await make_world(trust="sandbox", did=False)
    assert (await asyncio.wait_for(other.ask(other.own_phone), 5)).allowed
    livekit.go.set()
    started = await starting
    assert started["call_id"] in livekit.rooms
    assert await ledger(usd_of=started["call_id"]) == pytest.approx(0.15)


async def test_a_room_that_did_not_open_costs_nothing(sandbox, livekit):
    livekit.error = RuntimeError("no room")
    with pytest.raises(RuntimeError, match="no room"):
        await start_web(sandbox)
    assert await ledger() == 0
    async with system_session() as session:
        call = (await session.execute(select(Call).where(Call.workspace_id == sandbox.workspace_id))).scalar_one()
    assert (call.status, call.ended_reason) == ("failed", "room_failed")


async def test_a_refused_browser_call_is_on_record(sandbox, livekit):
    await flag("pools", {"sandbox": 0})
    with pytest.raises(ValueError, match="no calls left for today"):
        await start_web(sandbox)
    (audit,) = await audits(sandbox, "web")
    assert (audit.verdict, audit.reason_codes) == ("block", ["GLOBAL_POOL_EXHAUSTED"])
    assert livekit.rooms == []


@pytest.mark.parametrize("stop", ["paused", "lines"])
async def test_the_agent_joins_only_if_calls_may_still_start(sandbox, livekit, monkeypatch, stop):
    started = await start_web(sandbox)
    if stop == "paused":
        await flag("dialing_paused", {"paused": True})
    else:
        monkeypatch.setattr(get_settings(), "max_concurrent_calls", 0)
    with sandbox.scope(), pytest.raises(ValueError, match="busy, or calls are paused"):
        async with session_scope() as session:
            await call_service.connect_web_call(session, started["call_id"])


async def test_browser_calls_leave_the_lines_kept_for_wake_ups(monkeypatch):
    monkeypatch.setattr(get_settings(), "max_concurrent_calls", 2)
    async with system_session() as session:
        session.add(Call(workspace_id="platform", direction="web", status="in_progress", started_at=NOW))
    world = await make_world(trust="sandbox", did=False)
    assert (await web(world)).reason == "CONCURRENCY"
    assert (await world.ask(world.own_phone)).allowed


# --------------------------------------------------------------------------- #
#  Inbound calls
# --------------------------------------------------------------------------- #


async def answer(world):
    with system_scope("test"):
        async with session_scope() as session:
            try:
                return await inbound.resolve_inbound(
                    session, dialled=world.did, caller=number(), room_name=str(uuid.uuid4())
                )
            except inbound.InboundRejected as exc:
                await session.commit()  # as the route does
                return exc


async def reachable(**kwargs):
    world = await make_world(**kwargs)
    async with system_session() as session:
        row = (await session.execute(select(PhoneNumber).where(PhoneNumber.e164 == world.did))).scalar_one()
        row.agent_id, row.inbound_enabled = world.agent_id, True
    return world


@pytest.mark.parametrize("stop,code", [
    ("suspended", "WORKSPACE_SUSPENDED"), ("paused", "DIALING_PAUSED"), ("pool", "GLOBAL_POOL_EXHAUSTED"),
    ("workspace", "USER_CAP_USD"), ("calls", "GLOBAL_POOL_EXHAUSTED"), ("lines", "CONCURRENCY"),
])
async def test_an_inbound_call_is_refused(monkeypatch, stop, code):
    world = await reachable(trust="sandbox")
    if stop == "suspended":
        async with system_session() as session:
            (await session.get(Workspace, world.workspace_id)).trust_level = "suspended"
    elif stop == "paused":
        await flag("dialing_paused", {"paused": True})
    elif stop == "pool":
        await flag("pools", {"sandbox": 0})
    elif stop == "workspace":
        await flag(f"caps:{world.workspace_id}", {"sandbox": {"usd": 0}})
    else:
        monkeypatch.setattr(
            get_settings(), "global_daily_calls" if stop == "calls" else "max_concurrent_calls", 0
        )
    refused = await answer(world)
    assert isinstance(refused, inbound.InboundRejected) and code in str(refused)
    (audit,) = await audits(world, "inbound")
    assert (audit.verdict, audit.reason_codes) == ("block", [code])
    async with system_session() as session:
        found = await session.execute(select(Call.id).where(Call.workspace_id == world.workspace_id))
        assert found.first() is None
    assert await ledger() == 0


async def test_an_inbound_call_is_booked_and_ends_with_its_budget(monkeypatch):
    monkeypatch.setattr(get_settings(), "personal_reserve_pct", 0)
    world = await reachable(trust="sandbox")
    first = await answer(world)
    assert first["plan"]["max_duration_s"] == first["plan"]["agent_config"]["max_call_duration_s"] == 300
    assert await ledger(usd_of=first["call_id"]) == pytest.approx(0.15)
    # The sandbox allows $0.25 a workspace: 200 s are left of it.
    second = await answer(world)
    assert second["plan"]["max_duration_s"] == 200
    assert "USER_CAP_USD" in str(await answer(world))
    assert await ledger() == pytest.approx(0.25)


# --------------------------------------------------------------------------- #
#  Settling
# --------------------------------------------------------------------------- #


async def finalise(world, call_id: str, **report) -> None:
    with world.scope():
        async with session_scope() as session:
            await lifecycle.finalise(session, call_id, **{"now": NOW + timedelta(minutes=8), **report})


async def edit_call(call_id: str, **values) -> None:
    async with system_session() as session:
        call = await session.get(Call, call_id)
        for name, value in values.items():
            setattr(call, name, value)


LOST = {"source": FinalSource.RECONCILED, "status": "failed", "ended_reason": "worker_lost"}


async def test_a_lost_browser_call_keeps_its_booking(sandbox, livekit):
    call_id = (await start_web(sandbox))["call_id"]
    await edit_call(call_id, status="in_progress", started_at=NOW, answered_at=NOW)
    await finalise(sandbox, call_id, ended_at=NOW + timedelta(minutes=2), **LOST)
    assert await ledger(usd_of=call_id) == pytest.approx(0.15)
    # Its report arrives after all. The line may have been open for longer than it says.
    await finalise(sandbox, call_id, status="completed", metrics={"duration_s": 60, "cost": {"total": 0.02}})
    assert await ledger(usd_of=call_id) == pytest.approx(0.15)


async def test_a_late_report_never_lowers_what_was_settled(sandbox):
    """The worker stopped at 100 s and could not say so; the room was open until 335 s."""
    await sandbox.ask(sandbox.own_phone, state=AttemptState.ANSWERED)
    (call_id,) = sandbox.asked
    await edit_call(call_id, started_at=NOW, answered_at=NOW)
    await finalise(sandbox, call_id, ended_at=NOW + timedelta(seconds=335), **LOST)
    assert await ledger(usd_of=call_id) == pytest.approx(0.1675)
    report = {"status": "completed", "ended_at": NOW + timedelta(seconds=100)}
    await finalise(sandbox, call_id, metrics={"duration_s": 100, "cost": {"total": 0.02}}, **report)
    assert await ledger(usd_of=call_id) == pytest.approx(0.1675)
    assert await ledger(category="seconds") == 335


async def test_a_call_costs_as_long_as_the_line_was_open(sandbox):
    """Whatever the worker measured: the carrier charges from the answer to the end."""
    await sandbox.ask(sandbox.own_phone, state=AttemptState.ANSWERED)
    (call_id,) = sandbox.asked
    await edit_call(call_id, started_at=NOW, answered_at=NOW)
    await finalise(
        sandbox, call_id, status="completed", metrics={"duration_s": 60}, ended_at=NOW + timedelta(seconds=180)
    )
    assert await ledger(usd_of=call_id) == pytest.approx(0.09)


@pytest.mark.parametrize("state,answered", [(AttemptState.ANSWERED, True), (AttemptState.SIP_REQUESTED, False)])
async def test_a_cancelled_call_that_may_have_gone_on_keeps_its_booking(sandbox, state, answered):
    assert (await sandbox.ask(sandbox.own_phone, state=state)).allowed
    (call_id,) = sandbox.asked
    await edit_call(
        call_id, status="canceled", ended_reason="operator_hangup", started_at=NOW,
        answered_at=NOW if answered else None,
    )
    end = NOW + timedelta(minutes=2)
    await finalise(sandbox, call_id, ended_at=end, **{**LOST, "ended_reason": "unknown_outcome"})
    assert await ledger(usd_of=call_id) == pytest.approx(0.15)
    assert await ledger(category="seconds") == 300


@pytest.mark.parametrize("rate", [0.03, 0.10])
@pytest.mark.parametrize("worker_says,late", [(0.07, False), (0.07, True), (0.9, False), (0.9, True)])
async def test_a_call_costs_at_least_the_configured_rate(sandbox, monkeypatch, rate, worker_says, late):
    """The worker guesses what the line costs. Believing it would hide money from every limit."""
    for name in ("self_daily_usd", "pool_self_usd", "global_hourly_spike_usd", "lifetime_cap_usd"):
        monkeypatch.setattr(get_settings(), name, 100)
    monkeypatch.setattr(get_settings(), "call_cost_per_minute_usd", rate)
    await sandbox.ask(sandbox.own_phone, state=AttemptState.ANSWERED)
    (call_id,) = sandbox.asked
    assert await ledger(usd_of=call_id) == pytest.approx(rate * 5)
    await edit_call(call_id, started_at=NOW, answered_at=NOW, last_heartbeat_at=NOW + timedelta(seconds=60))
    if late:
        await finalise(sandbox, call_id, ended_at=NOW + timedelta(seconds=60), **LOST)
        assert await ledger(usd_of=call_id) == pytest.approx(rate * 5), "nobody measured it yet"
    metrics = {"duration_s": 300, "cost": {"total": worker_says}}
    for _ in range(2):
        await finalise(sandbox, call_id, status="completed", metrics=metrics, ended_at=NOW + timedelta(minutes=5))
    assert await ledger(usd_of=call_id) == pytest.approx(max(rate * 5, worker_says))


async def test_a_lost_call_that_ran_on_costs_more_than_its_booking(sandbox):
    await sandbox.ask(sandbox.own_phone, state=AttemptState.ANSWERED)
    (call_id,) = sandbox.asked
    await edit_call(call_id, started_at=NOW, answered_at=NOW)
    await finalise(sandbox, call_id, ended_at=NOW + timedelta(minutes=6), **LOST)
    assert await ledger(usd_of=call_id) == pytest.approx(0.18)


async def test_a_report_without_a_price_is_charged_by_the_minute(sandbox):
    await sandbox.ask(sandbox.own_phone, state=AttemptState.ANSWERED)
    (call_id,) = sandbox.asked
    await edit_call(call_id, started_at=NOW, answered_at=NOW)
    end = NOW + timedelta(seconds=120)
    await finalise(sandbox, call_id, status="completed", metrics={"duration_s": 120}, ended_at=end)
    assert await ledger(usd_of=call_id) == pytest.approx(0.06)


async def test_a_call_nobody_answered_costs_nothing(sandbox):
    await sandbox.ask(sandbox.own_phone, state=AttemptState.SIP_REQUESTED)
    (call_id,) = sandbox.asked
    await finalise(sandbox, call_id, status="no_answer", ended_reason="no_answer", sip_status_code=480)
    assert await ledger(usd_of=call_id) == 0 and await ledger(category="calls") == 1


class Rooms:
    """Every room is still there, says LiveKit, or it cannot say."""

    def __init__(self, exists: bool | None) -> None:
        self.exists, self.deleted = exists, []

    async def room_exists(self, _room):
        return self.exists

    async def hangup(self, room):
        self.deleted.append(room)


@pytest.mark.parametrize("exists", [True, None])
@pytest.mark.parametrize("beating", [False, True])
@pytest.mark.parametrize("direction", ["inbound", "web"])
async def test_a_call_whose_worker_died_ends_a_minute_after_its_budget(sandbox, direction, beating, exists):
    """Nothing but the reconciler ends it: these calls have no limit at the carrier."""
    started = NOW + timedelta(days=200)  # long after everything other tests left
    async with system_session() as session:
        call = Call(
            workspace_id=sandbox.workspace_id, direction=direction, status="in_progress", room_name=f"r-{uuid.uuid4()}",
            started_at=started, last_heartbeat_at=started + timedelta(seconds=20),
            call_metadata={"plan": {"max_duration_s": 200}},
        )
        session.add(call)
    rooms = Rooms(exists)

    async def look(seconds: float) -> str:
        now = started + timedelta(seconds=seconds)
        if beating:
            await edit_call(call.id, last_heartbeat_at=now)
        await reconcile_once(rooms=rooms, clock=FakeClock(now))
        async with system_session() as session:
            return (await session.get(Call, call.id)).ended_reason

    assert await look(215) is None and call.room_name not in rooms.deleted
    assert await look(231) == "worker_lost" and call.room_name in rooms.deleted
    assert await ledger(usd_of=call.id) == pytest.approx(231 / 60 * 0.03, abs=1e-3)
    assert reconciler.OVERDUE_GRACE_S + loop.RECONCILE_EVERY_S <= 60


async def test_a_long_outage_does_not_use_up_the_budget(sandbox):
    """Nobody knows when the call ended, and its room is gone: it had its time, no more."""
    started = NOW + timedelta(days=300)
    async with system_session() as session:
        call = Call(workspace_id=sandbox.workspace_id, direction="inbound", status="in_progress", started_at=started)
        session.add(call)
    await reconcile_once(rooms=Rooms(False), clock=FakeClock(started + timedelta(hours=9)))
    assert await ledger(usd_of=call.id) == pytest.approx(330 / 60 * 0.03)


# --------------------------------------------------------------------------- #
#  Verification calls, and a permit without its attempt
# --------------------------------------------------------------------------- #


async def _typed_in(world, phone: str) -> None:
    async with system_session() as session:
        session.add(UserPhone(workspace_id=world.workspace_id, user_id=world.user_id, e164=phone))


async def test_a_stranger_gets_three_codes_a_week_whoever_asks():
    phone, worlds = number(), [await make_world(trust="sandbox", did=False) for _ in range(5)]
    got = []
    for day, world in enumerate(worlds):
        await _typed_in(world, phone)
        decision = await world.ask(
            phone, requested_purpose="verification", state=AttemptState.ENDED, now=NOW + timedelta(days=day)
        )
        got.append(decision.allowed)
        assert decision.allowed or decision.reasons == (R.VERIFY_CAP,)
    assert got == [True, True, True, False, False]


async def test_one_account_asks_for_five_codes_a_week(sandbox):
    got = []
    for day in range(7):
        phone = number()
        await _typed_in(sandbox, phone)
        decision = await sandbox.ask(
            phone, requested_purpose="verification", state=AttemptState.ENDED, now=NOW + timedelta(days=day)
        )
        got.append(decision.allowed)
    assert got == [True] * 5 + [False] * 2


async def test_a_permit_whose_attempt_is_gone_dials_nobody(sandbox):
    decision = await sandbox.ask(sandbox.own_phone)
    (call_id,), permit = sandbox.asked, decision.permit
    async with system_session() as session:
        (await session.get(Call, call_id)).attempt_id = None
        await session.flush()
        await session.execute(
            delete(BriefAttempt).where(BriefAttempt.id == permit.attempt_id).execution_options(synchronize_session=False)
        )
    clock = FakeClock(NOW)
    journal = DatabaseJournal(
        workspace_id=sandbox.workspace_id, call_id=call_id, attempt_id=permit.attempt_id, owner="me", clock=clock
    )
    plan = CallPlan(
        call_id=call_id, workspace_id=sandbox.workspace_id, attempt_id=permit.attempt_id, phone=permit.phone,
        purpose="service", timezone="Asia/Kolkata", call_token="t", caller_id_e164=permit.caller_id,
    )
    assert permit.caller_id == SHARED_DID
    with fake_telephony() as fake, pytest.raises(DialAborted):
        await place_call(permit, plan, journal, clock=clock)
    assert fake.sip_requests == []
