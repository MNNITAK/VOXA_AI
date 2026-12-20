"""The brief dialer: priorities, capacity, cancels, retries, recovery, series (ARCHITECTURE §5).

Database, gate, permit and journal are real; only the phone is ``FakeTelephony``.
Most tests run on a clock that says Monday noon in India, long before anything
other tests left due.
"""

from __future__ import annotations

import asyncio
import itertools
import os
import signal
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest  # noqa: E402
from sqlalchemy import func, select, update  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine  # noqa: E402

from control_plane.briefs import cancel as cancelling  # noqa: E402
from control_plane.briefs import analysis, completion, lifecycle, service, settle, wording  # noqa: E402
from control_plane.briefs.cancel import cancel_and_hang_up  # noqa: E402
from control_plane.compliance.gate import Decision, ReasonCode  # noqa: E402
from control_plane.compliance.permit import DialPermit  # noqa: E402
from control_plane.db import session as db_session  # noqa: E402
from control_plane.db.models import (  # noqa: E402
    Agent,
    BriefAttempt,
    Call,
    CallBrief,
    Campaign,
    Event,
    Job,
    PhoneNumber,
    UsageLedger,
    Workspace,
)
from control_plane.db.session import session_scope  # noqa: E402
from control_plane.metering import lines  # noqa: E402
from control_plane.scheduler import claim, dialer, reconciler  # noqa: E402
from control_plane.scheduler.dialer import Dialer, claim_brief, finish_dials, fire_now  # noqa: E402
from control_plane.scheduler.journal import DatabaseJournal  # noqa: E402
from control_plane.scheduler.loop import Pulse  # noqa: E402
from control_plane.scheduler.reconciler import reconcile_once  # noqa: E402
from control_plane.scheduler.recurrence import materialise_once  # noqa: E402
from control_plane.services import calls as call_service  # noqa: E402
from control_plane.services import inbound  # noqa: E402
from control_plane.sim import (  # noqa: E402
    CRASH_POINTS,
    CrashingJournal,
    Dial,
    Outcome,
    SimulatedCrash,
    fake_telephony,
)
from control_plane.sim.headless import sim_worker  # noqa: E402
from control_plane.tenancy import with_scope  # noqa: E402
from control_plane.tenancy.guard import install_guard  # noqa: E402
from control_plane.tenancy.queries import NotFound  # noqa: E402
from control_plane.tenancy.scope import system_scope  # noqa: E402
from core.briefs.schedule import next_occurrence  # noqa: E402
from core.config.schemas import AgentConfig  # noqa: E402
from core.config.settings import get_settings  # noqa: E402
from core.sim import HangUp, LoopClock, ScriptedAgent, ScriptedCaller, in_virtual_time, sim_agent_config  # noqa: E402
from core.sim.vtime import DEFAULT_START, real_io  # noqa: E402
from core.utils.clock import FakeClock  # noqa: E402
from tests.calls import park_other_dials  # noqa: E402
from tests.compliance_world import clean_slate, roomy  # noqa: E402
from tests.db import system_session  # noqa: E402
from tests.gate import SHARED_DID  # noqa: E402
from tests.gate import allow as open_gate  # noqa: E402

IST = "Asia/Kolkata"
NOON = datetime(2026, 1, 5, 12, 0, tzinfo=ZoneInfo(IST))
_numbers = itertools.count(919820000000)


@pytest.fixture(autouse=True)
async def _ready(monkeypatch):
    await clean_slate()
    await park_other_dials()
    async with system_session() as session:  # lines that earlier tests left busy
        await session.execute(update(Call).where(Call.final_source == "none").values(final_source="reconciled"))

    async def ready(*_args):
        return None

    monkeypatch.setattr(call_service, "_require_ready", ready)
    # Who may be called when is tested in test_compliance_gate.py, through this dialer.
    monkeypatch.setattr(dialer, "can_dial", open_gate)
    roomy(monkeypatch)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(NOON.astimezone(timezone.utc))


async def make_workspace(*, number: bool = False) -> tuple[str, str]:
    """``(workspace_id, agent_id)``."""
    async with system_session() as session:
        workspace = Workspace(name="Asha Dental")
        session.add(workspace)
        await session.flush()
        config = AgentConfig(name="Riya", goal="Help.").model_dump(mode="json")
        agent = Agent(workspace_id=workspace.id, name="Riya", config=config)
        session.add(agent)
        if number:
            session.add(
                PhoneNumber(
                    workspace_id=workspace.id, e164=f"+{next(_numbers)}", outbound_trunk_id="ST_own",
                    registered_at=NOON,
                )
            )
        await session.flush()
        return workspace.id, agent.id


async def make_brief(
    place: tuple[str, str], *, at: datetime = NOON, schedule: dict | None = None, spec: dict | None = None, **values
) -> str:
    """A brief due ``at``. A wake-up unless ``kind`` says otherwise."""
    workspace_id, agent_id = place
    kind = values.pop("kind", "wakeup")
    phone = values.pop("target_phone", None) or f"+{next(_numbers)}"
    own = kind in ("wakeup", "reminder")
    body = {
        "kind": kind,
        "target": {"phone": phone, "name": "Meera"},
        "objective": "Make sure they are awake.",
        "constraints": {"disclose_ai": not own},
        "schedule": {"timezone": IST, **(schedule or {})},
        **(spec or {}),
    }
    async with system_session() as session:
        brief = CallBrief(
            workspace_id=workspace_id, agent_id=agent_id, kind=kind, status="scheduled", target_phone=phone,
            requested_purpose="personal_self" if own else "service", tz=IST, spec=body, next_attempt_at=at,
            **{"run_at": at, **values},
        )
        session.add(brief)
    return brief.id


async def brief_of(brief_id: str) -> CallBrief:
    async with system_session() as session:
        return await session.get(CallBrief, brief_id)


async def attempts_of(brief_id: str) -> list[tuple[BriefAttempt, Call]]:
    async with system_session() as session:
        found = await session.execute(
            select(BriefAttempt, Call)
            .join(Call, Call.id == BriefAttempt.call_id)
            .where(BriefAttempt.brief_id == brief_id)
            .order_by(BriefAttempt.attempt_no)
        )
        return [tuple(row) for row in found.all()]


async def status_of(brief_id: str) -> tuple[str, str | None]:
    brief = await brief_of(brief_id)
    return brief.status, brief.failure_reason


async def due_in(brief_id: str, clock: FakeClock) -> float:
    return ((await brief_of(brief_id)).next_attempt_at - clock.now()).total_seconds()


async def report(brief_id: str, clock: FakeClock, **values) -> None:
    """The worker's report about the latest call of a brief."""
    _, call = (await attempts_of(brief_id))[-1]
    with with_scope(call.workspace_id):
        async with session_scope() as session:
            await lifecycle.finalise(session, call.id, **{"status": "completed", "now": clock.now(), **values})


async def limit_to(monkeypatch, count: int, *, reserve: int = 0) -> None:
    """``count`` more calls may run, the last ``reserve`` of them personal."""
    async with session_scope() as session:
        before = await lines.free_lines(session)
        limit = get_settings().max_concurrent_calls - before.personal + count
        monkeypatch.setattr(get_settings(), "max_concurrent_calls", limit)
        monkeypatch.setattr(get_settings(), "personal_reserve_pct", 100 * reserve // limit)
        assert await lines.free_lines(session) == lines.Lines(personal=count, others=count - reserve)


def gate(monkeypatch, *verdicts: Decision | Callable) -> None:
    """Answers of the gate, in order; the last one repeats."""
    queue = list(verdicts)

    async def decide(session, request):
        verdict = queue.pop(0) if len(queue) > 1 else queue[0]
        return verdict if isinstance(verdict, Decision) else await verdict(session, request)

    monkeypatch.setattr(dialer, "can_dial", decide)


HEARD = [{"speaker": "user", "text": "I am up"}]


# --------------------------------------------------------------------------- #
#  Firing and fairness
# --------------------------------------------------------------------------- #


async def test_fifty_wake_ups_ring_within_30_seconds_under_load(monkeypatch):
    """Two schedulers, 200 business calls already queued, everything on the real
    clock and on connection pools of the size production uses."""
    engine = create_async_engine(db_session.engine.url, pool_size=5, max_overflow=10)
    pooled = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    install_guard(pooled, engine)
    business = [await make_workspace(number=True) for _ in range(4)]
    home = [await make_workspace() for _ in range(5)]
    now = datetime.now(timezone.utc)
    due = now + timedelta(seconds=6)
    window = {"window": {"start": "00:00", "end": "00:00"}}
    for n in range(200):
        await make_brief(business[n % 4], kind="followup", at=now - timedelta(minutes=1), schedule=window)
    wakeups = [await make_brief(home[n % 5], at=due) for n in range(50)]
    await limit_to(monkeypatch, 100, reserve=50)
    monkeypatch.setattr(db_session, "SessionLocal", pooled)

    stop = asyncio.Event()
    with fake_telephony() as fake:  # everybody picks up, and stays on the line
        loops = [asyncio.create_task(Dialer(owner=f"scheduler-{n}").run(stop)) for n in range(2)]
        try:
            async with asyncio.timeout(60):
                while len(fake.sip_requests) < 100:
                    await asyncio.sleep(0.1)
                await asyncio.sleep(1.5)  # nobody may dial more than that
        finally:
            stop.set()
            await asyncio.gather(*loops)
    monkeypatch.undo()
    await engine.dispose()

    assert len(fake.sip_requests) == len(set(fake.sip_requests)) == 100
    late = []
    for brief_id in wakeups:
        ((attempt, _),) = await attempts_of(brief_id)
        late.append((attempt.sip_requested_at - due).total_seconds())
    assert len(late) == 50 and min(late) >= 0
    assert max(late) < 30, f"the slowest wake-up was {max(late):.1f} s late"


async def test_personal_calls_and_urgent_ones_go_first(clock):
    place = await make_workspace()
    phones = {}
    for name, values in {
        "old": {"kind": "followup", "at": NOON - timedelta(hours=1)},
        "asked": {"kind": "followup", "priority": 50},
        "wakeup": {},
    }.items():
        phones[name] = f"+{next(_numbers)}"
        await make_brief(place, target_phone=phones[name], **values)
    with fake_telephony(clock=clock):
        order = [b.id for b in await claim.due_briefs(now=clock.now())]
    assert [(await brief_of(i)).target_phone for i in order] == [phones[n] for n in ("wakeup", "asked", "old")]


async def test_one_workspace_cannot_fill_the_queue(clock):
    crowded, quiet = await make_workspace(), await make_workspace()
    for _ in range(30):
        await make_brief(crowded, kind="followup", at=NOON - timedelta(hours=1))
    mine = await make_brief(quiet, kind="followup")
    due = await claim.due_briefs(now=clock.now())
    assert mine in [b.id for b in due]
    assert len(due) == claim.PER_WORKSPACE + 1


async def test_business_calls_never_take_the_personal_reserve(monkeypatch, clock):
    place = await make_workspace()
    await limit_to(monkeypatch, 3, reserve=2)
    work = [await make_brief(place, kind="followup", at=NOON - timedelta(minutes=5)) for _ in range(3)]
    with fake_telephony(clock=clock) as fake:
        await Dialer(clock=clock).drain()
        assert len(fake.sip_requests) == 1
        own = [await make_brief(place) for _ in range(3)]
        await Dialer(clock=clock).drain()
        assert len(fake.sip_requests) == 3
    assert sorted([(await status_of(b))[0] for b in own]) == ["in_progress", "in_progress", "scheduled"]
    # Waiting for a line changes nothing about a brief.
    waiting = [b for b in [await brief_of(i) for i in work] if b.status == "scheduled"]
    assert [b.next_attempt_at for b in waiting] == [NOON - timedelta(minutes=5)] * 2


async def test_browser_and_inbound_calls_never_take_the_personal_reserve(monkeypatch, clock):
    place = await make_workspace()
    async with system_session() as session:
        number = PhoneNumber(
            workspace_id=place[0], e164=f"+{next(_numbers)}", agent_id=place[1], inbound_enabled=True
        )
        session.add(number)
        waiting = [
            Call(workspace_id=place[0], agent_id=place[1], direction="web", status="queued", room_name=f"w{n}")
            for n in range(6)
        ]
        session.add_all(waiting)
        await session.flush()
        (await session.get(Workspace, place[0])).trust_level = "approved"
        session.add_all(  # let in by start_web_call()
            UsageLedger(
                workspace_id=place[0], day=NOON.date(), source_kind="web_call", source_id=call.id,
                category="seconds", pool="approved", amount=300,
            )
            for call in waiting
        )

    async def connect(call_id):
        with with_scope(place[0]):
            async with session_scope() as session:
                await call_service.connect_web_call(session, call_id)

    async def answer(n):
        with system_scope("test"):
            async with session_scope() as session:
                await inbound.resolve_inbound(session, dialled=number.e164, caller=None, room_name=f"in-{n}")

    async def usable(*_args):
        return {"ready": True, "missing_credentials": {}}

    async def dispatched(**_kwargs):
        return None

    monkeypatch.setattr(inbound.credential_service, "agent_readiness", usable)
    monkeypatch.setattr(call_service.telephony, "dispatch_agent", dispatched)
    await limit_to(monkeypatch, 5, reserve=2)
    brief_id = await make_brief(place)
    with fake_telephony(clock=clock) as fake:
        # All at once: the last free line must not be given away twice.
        answers = await asyncio.gather(
            *(connect(c.id) for c in waiting), *(answer(n) for n in range(6)), return_exceptions=True
        )
        assert answers.count(None) == 3
        assert {type(a) for a in answers if a} <= {ValueError, inbound.InboundRejected}
        with with_scope(place[0]):
            async with session_scope() as session:
                with pytest.raises(ValueError, match="busy"):
                    await call_service.start_web_call(session, agent_id=place[1])
        await Dialer(clock=clock).drain()
        assert len(fake.sip_requests) == 1
    assert (await status_of(brief_id))[0] == "in_progress"


@pytest.mark.parametrize("personal", [False, True])
async def test_workspaces_take_turns_for_the_last_line(monkeypatch, clock, personal):
    crowded, quiet = await make_workspace(), await make_workspace()
    values = {} if personal else {"kind": "followup"}
    for _ in range(12):  # they waited longer, and are urgent
        await make_brief(crowded, at=NOON - timedelta(minutes=5), priority=50, **values)
    mine = [await make_brief(quiet, at=NOON - timedelta(minutes=n), **values) for n in (1, 2)]
    await limit_to(monkeypatch, 1)
    order = []
    with fake_telephony(clock=clock) as fake:
        for _ in range(5):
            await Dialer(clock=clock).drain()
            async with system_session() as session:
                live = (await session.execute(select(Call).where(Call.final_source == "none"))).scalar_one()
                order.append("quiet" if live.brief_id in mine else "crowded")
                live.final_source, live.status = "reported", "completed"
            clock.advance(20)
    assert len(fake.sip_requests) == 5
    assert order == ["crowded", "quiet", "crowded", "quiet", "crowded"]


async def test_a_call_that_is_not_personal_after_all_cannot_use_the_reserve(monkeypatch, clock):
    """The phone was un-verified after the brief was made."""
    async def not_own(session, request):
        decision = await open_gate(session, request)
        return replace(decision, effective_purpose="service")

    gate(monkeypatch, not_own)
    place = await make_workspace()
    brief_id = await make_brief(place)
    await limit_to(monkeypatch, 1, reserve=1)
    with fake_telephony(clock=clock) as fake:
        await Dialer(clock=clock).drain()
        assert fake.sip_requests == [] and await attempts_of(brief_id) == []
        assert (await brief_of(brief_id)).requested_purpose == "service"
        await limit_to(monkeypatch, 1)
        await Dialer(clock=clock).drain()
        assert len(fake.sip_requests) == 1


# --------------------------------------------------------------------------- #
#  fire_now
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("_round", range(5))
async def test_fire_now_and_the_loop_share_the_last_line(monkeypatch, clock, _round):
    place = await make_workspace()
    looped = await make_brief(place, kind="followup")
    fired = await make_brief(place, kind="followup", at=NOON + timedelta(days=1))
    await limit_to(monkeypatch, 1)
    with fake_telephony(clock=clock) as fake, with_scope(place[0]):
        claimed, _ = await asyncio.gather(fire_now(fired, clock=clock), Dialer(clock=clock).drain())
        await finish_dials()
        assert len(fake.sip_requests) == 1
    states = [(await status_of(b))[0] for b in (looped, fired)]
    assert sorted(states) == ["in_progress", "scheduled"]
    assert claimed.status == ("dialing" if states[1] == "in_progress" else "full")


async def test_many_claims_of_one_brief_dial_once(clock):
    place = await make_workspace()
    brief_id = await make_brief(place)
    with fake_telephony(clock=clock) as fake, with_scope(place[0]):
        claims = await asyncio.gather(
            *(fire_now(brief_id, clock=clock) for _ in range(4)), Dialer(clock=clock).drain()
        )
        await finish_dials()
        assert len(fake.sip_requests) == 1
    assert [c.status for c in claims[:4]].count("dialing") <= 1


async def test_fire_now_ignores_the_schedule_but_not_the_gate(monkeypatch, clock):
    place, other = await make_workspace(), await make_workspace()
    tomorrow = NOON + timedelta(days=1)
    brief_id = await make_brief(
        place, kind="followup", at=tomorrow, schedule={"window": {"start": "07:00", "end": "08:00"}}
    )
    later = Decision("defer", (ReasonCode.OUTSIDE_HOURS,), retry_at=NOON + timedelta(hours=20))
    gate(monkeypatch, later, open_gate)
    with fake_telephony(clock=clock) as fake, with_scope(place[0]):
        refused = await fire_now(brief_id, clock=clock)
        assert (refused.status, refused.reasons) == ("deferred", ("OUTSIDE_HOURS",))
        assert fake.sip_requests == [] and (await brief_of(brief_id)).next_attempt_at == tomorrow
        fired = await fire_now(brief_id, clock=clock)
        await finish_dials()
        assert fired.status == "dialing" and len(fake.sip_requests) == 1
        assert (await attempts_of(brief_id))[0][1].id == fired.call_id
    with with_scope(other[0]), pytest.raises(NotFound):
        await fire_now(brief_id, clock=clock)


@pytest.mark.parametrize("values", [{"paused_at": NOON}, {"is_series": True}, {"status": "draft"}, {"cancelled_at": NOON}])
async def test_what_is_not_waiting_is_never_dialled(clock, values):
    place = await make_workspace()
    status = values.pop("status", None)
    brief_id = await make_brief(place, **values)
    if status:
        async with system_session() as session:
            (await session.get(CallBrief, brief_id)).status = status
    with fake_telephony(clock=clock) as fake, with_scope(place[0]):
        assert (await fire_now(brief_id, clock=clock)).status == "skipped"
        await Dialer(clock=clock).drain()
        assert fake.sip_requests == []


# --------------------------------------------------------------------------- #
#  Deferred, refused, too late
# --------------------------------------------------------------------------- #


async def test_a_deferred_brief_leaves_no_trace_and_waits(monkeypatch, clock):
    place = await make_workspace()
    brief_id = await make_brief(place, kind="followup")
    opens = NOON + timedelta(hours=21)
    gate(monkeypatch, Decision("defer", (ReasonCode.OUTSIDE_HOURS,), retry_at=opens), open_gate)
    with fake_telephony(clock=clock) as fake:
        await Dialer(clock=clock).drain()
        brief = await brief_of(brief_id)
        assert (brief.status, brief.next_attempt_at, brief.attempts_made) == ("scheduled", opens, 0)
        assert await attempts_of(brief_id) == [] and fake.sip_requests == []
        async with system_session() as session:
            count = select(func.count(Call.id)).where(Call.brief_id == brief_id)
            assert (await session.execute(count)).scalar_one() == 0
        clock.set(opens)
        await Dialer(clock=clock).drain()
        assert len(fake.sip_requests) == 1
    assert (await brief_of(brief_id)).deferred_since is None


async def test_a_wake_up_that_cannot_ring_soon_fails_at_once(monkeypatch, clock):
    """Its owner can still be told. A business call just waits."""
    place = await make_workspace()
    paused = Decision("defer", (ReasonCode.DIALING_PAUSED,), retry_at=NOON + timedelta(minutes=5))
    gate(monkeypatch, paused)
    told = []

    async def emit(session, type, **event):
        told.append((str(type), event["payload"]["brief_id"], event["payload"].get("failure_reason")))

    monkeypatch.setattr(completion, "emit", emit)
    own, work = await make_brief(place), await make_brief(place, kind="followup")
    with fake_telephony(clock=clock):
        await Dialer(clock=clock).drain()
    assert await status_of(own) == ("failed", "DIALING_PAUSED")
    assert await status_of(work) == ("scheduled", None)
    assert told == [("brief.failed", own, "DIALING_PAUSED")]


async def test_a_wake_up_waits_for_a_line_in_short_steps_until_its_grace_ends(monkeypatch, clock):
    place = await make_workspace()
    gate(monkeypatch, Decision("defer", (ReasonCode.CONCURRENCY,), retry_at=NOON + timedelta(days=1)))
    brief_id = await make_brief(place)
    with fake_telephony(clock=clock) as fake:
        for _ in range(3):
            await Dialer(clock=clock).drain()
            assert await due_in(brief_id, clock) <= 5
            clock.advance(5)
        clock.advance(15 * 60)
        await Dialer(clock=clock).drain()
        assert fake.sip_requests == []
    assert await status_of(brief_id) == ("failed", "MISSED")


async def test_one_error_does_not_end_a_brief_the_gate_put_off(monkeypatch, clock):
    place = await make_workspace()
    brief_id = await make_brief(place, kind="followup")

    async def broken(session, request):
        raise RuntimeError("the database is away")

    tomorrow = NOON + timedelta(hours=12)
    gate(monkeypatch, Decision("defer", (ReasonCode.OUTSIDE_HOURS,), retry_at=tomorrow), broken, broken, open_gate)
    with fake_telephony(clock=clock) as fake:
        await Dialer(clock=clock).drain()
        clock.set(tomorrow)
        for _ in range(2):
            await Dialer(clock=clock).drain()
            assert await status_of(brief_id) == ("scheduled", None)
            clock.advance(61)
        await Dialer(clock=clock).drain()
        assert len(fake.sip_requests) == 1
    brief = await brief_of(brief_id)
    assert brief.failing_since is None and brief.deferred_since is None


@pytest.mark.parametrize("kind,hours", [("wakeup", 0.25), ("followup", 6)])
async def test_errors_that_do_not_stop_end_the_brief(monkeypatch, clock, kind, hours):
    place = await make_workspace()
    brief_id = await make_brief(place, kind=kind)

    async def broken(session, request):
        raise RuntimeError("always")

    gate(monkeypatch, broken)
    await Dialer(clock=clock).drain()
    clock.advance(hours * 3600 - 1)
    await Dialer(clock=clock).drain()
    assert await status_of(brief_id) == ("scheduled", None)
    clock.advance(61)
    await Dialer(clock=clock).drain()
    assert await status_of(brief_id) == ("failed", "INTERNAL_ERROR" if kind == "followup" else "MISSED")


async def test_a_refused_brief_fails_with_the_reason_and_a_record(monkeypatch, clock):
    place = await make_workspace()
    gate(monkeypatch, Decision("block", (ReasonCode.ON_DNC,)))
    brief_id = await make_brief(place, kind="followup")
    with fake_telephony(clock=clock) as fake:
        await Dialer(clock=clock).drain()
        assert fake.sip_requests == []
    assert await status_of(brief_id) == ("failed", "ON_DNC")
    ((attempt, call),) = await attempts_of(brief_id)
    assert (attempt.state, call.status, call.ended_reason) == ("abandoned", "failed", "blocked")


@pytest.mark.parametrize(
    "kind,late,state",
    [
        ("wakeup", timedelta(minutes=14), "in_progress"),
        ("wakeup", timedelta(minutes=16), "failed"),
        ("followup", timedelta(hours=5), "in_progress"),
        ("followup", timedelta(hours=7), "failed"),
    ],
)
async def test_after_an_outage_only_briefs_within_their_grace_ring(clock, kind, late, state):
    place = await make_workspace()
    brief_id = await make_brief(place, kind=kind, at=NOON - late)
    with fake_telephony(clock=clock):
        await Dialer(clock=clock).drain()
    assert await status_of(brief_id) == (state, "MISSED" if state == "failed" else None)


async def test_an_expired_brief_is_not_dialled(clock):
    place = await make_workspace()
    brief_id = await make_brief(place, expires_at=NOON - timedelta(seconds=1))
    with fake_telephony(clock=clock) as fake:
        await Dialer(clock=clock).drain()
        assert fake.sip_requests == []
    assert await status_of(brief_id) == ("failed", "EXPIRED")


async def test_bad_briefs_do_not_hold_up_the_others(monkeypatch, clock):
    place = await make_workspace()
    unreadable = await make_brief(place, at=NOON - timedelta(minutes=3), spec={"kind": "nonsense"})
    no_agent = await make_brief((place[0], None), at=NOON - timedelta(minutes=3))
    unlucky = await make_brief(place, at=NOON - timedelta(minutes=3))
    good = await make_brief(place)

    async def broken(session, request):
        if request.brief_id == unlucky:
            raise RuntimeError("boom")
        return await open_gate(session, request)

    gate(monkeypatch, broken)
    with fake_telephony(clock=clock, default=Dial(ring_s=0)) as fake:
        await Dialer(clock=clock).drain()
        await Dialer(clock=clock).drain()
        assert len(fake.sip_requests) == 1
    assert await status_of(unreadable) == ("failed", "INVALID_BRIEF")
    assert await status_of(no_agent) == ("failed", "AGENT_NOT_READY")
    assert await due_in(unlucky, clock) == 60
    assert (await status_of(good))[0] == "in_progress"


# --------------------------------------------------------------------------- #
#  Cancel (§5.4)
# --------------------------------------------------------------------------- #


async def cancel(place: tuple[str, str], brief_id: str, clock: FakeClock) -> None:
    with with_scope(place[0]):
        async with session_scope() as session:
            await cancel_and_hang_up(session, brief_id, now=clock.now())


class CancelAt:
    """A journal that cancels the brief just before or after one of its steps."""

    def __init__(self, inner: DatabaseJournal, point: str, act) -> None:
        self.inner, self.point, self.act = inner, point, act

    def __getattr__(self, name: str):
        step = getattr(self.inner, name)

        async def run(*args, **kwargs):
            if self.point == f"before:{name}":
                await self.act()
            result = await step(*args, **kwargs)
            if self.point == f"after:{name}":
                await self.act()
            return result

        return run


@pytest.mark.parametrize(
    "point,rooms_made",
    [
        ("before:consume_permit", 0),  # between TX1 and step 1
        ("after:consume_permit", 1),
        ("before:record_dispatch", 1),
        ("after:record_dispatch", 1),
        ("after:still_wanted", 1),  # the last moment before SIP
    ],
)
async def test_a_cancel_before_sip_means_the_phone_never_rings(monkeypatch, clock, point, rooms_made):
    place = await make_workspace()
    brief_id = await make_brief(place)
    monkeypatch.setattr(
        dialer, "DatabaseJournal",
        lambda **kw: CancelAt(DatabaseJournal(**kw), point, lambda: cancel(place, brief_id, clock)),
    )
    with fake_telephony(clock=clock) as fake:
        made = []
        dispatch = fake._dispatch
        fake._dispatch = lambda plan: made.append(1) or dispatch(plan)
        await Dialer(clock=clock).drain()
        assert fake.sip_requests == [] and fake.rooms == {} and len(made) == rooms_made
    ((attempt, call),) = await attempts_of(brief_id)
    assert (attempt.state, call.status) == ("abandoned", "canceled") and call.ended_at
    assert (await status_of(brief_id))[0] == "cancelled"


async def test_a_cancel_while_ringing_deletes_the_room(monkeypatch, clock):
    place = await make_workspace()
    brief_id = await make_brief(place)
    with fake_telephony(clock=clock) as fake:
        monkeypatch.setattr(cancelling, "telephony", fake)

        async def ring(room, dial, journal):
            await cancel(place, brief_id, clock)
            assert room.deleted.is_set()
            return 487

        fake._ring = ring
        await Dialer(clock=clock).drain()
        assert len(fake.sip_requests) == 1 and fake.rooms == {}
    ((attempt, call),) = await attempts_of(brief_id)
    assert (attempt.state, call.status, (await status_of(brief_id))[0]) == ("ended", "canceled", "cancelled")


async def test_a_cancel_mid_call_hangs_up_and_keeps_the_transcript(monkeypatch, clock):
    place = await make_workspace()
    brief_id = await make_brief(place)
    with fake_telephony(clock=clock) as fake:
        monkeypatch.setattr(cancelling, "telephony", fake)
        await Dialer(clock=clock).drain()
        await cancel(place, brief_id, clock)
        assert fake.rooms == {}
        await report(brief_id, clock, transcript=HEARD)
        await cancel(place, brief_id, clock)  # again: nothing happens
    ((_, call),) = await attempts_of(brief_id)
    assert (call.status, call.transcript, (await status_of(brief_id))[0]) == ("canceled", HEARD, "cancelled")


async def test_a_cancel_whose_room_could_not_be_deleted_is_repeated(monkeypatch, clock):
    """By a second click, and by the reconciler although the worker is still talking."""
    place = await make_workspace()
    clicked, left = [await make_brief(place) for _ in range(2)]
    with fake_telephony(clock=clock) as fake:
        await Dialer(clock=clock).drain()
        rooms = {b: (await attempts_of(b))[0][1].room_name for b in (clicked, left)}
        deleted = []

        async def away(room):
            return False

        async def back(room):
            deleted.append(room)
            return True

        monkeypatch.setattr(cancelling.telephony, "hangup", away)
        for brief_id in (clicked, left):
            await cancel(place, brief_id, clock)
        monkeypatch.setattr(cancelling.telephony, "hangup", back)
        await cancel(place, clicked, clock)
        assert deleted == [rooms[clicked]]
        async with system_session() as session:
            await session.execute(update(Call).where(Call.brief_id == left).values(last_heartbeat_at=clock.now()))
        clock.advance(20)
        await reconcile_once(clock=clock)
        assert rooms[left] in deleted
        await report(left, clock, status="completed", transcript=HEARD)
        await report(clicked, clock, status="completed", transcript=HEARD)
        deleted.clear()
        await cancel(place, clicked, clock)
        await reconcile_once(clock=clock)
        assert deleted == [] and len(fake.sip_requests) == 2
    assert (await status_of(left))[0] == (await status_of(clicked))[0] == "cancelled"


async def test_a_livekit_that_does_not_answer_cannot_stall_the_reconciler(monkeypatch, clock):
    place = await make_workspace()
    monkeypatch.setattr(reconciler, "ROOM_S", 0.2)
    monkeypatch.setattr(reconciler, "ROOMS_S", 0.5)
    async with system_session() as session:
        session.add_all(
            Call(workspace_id=place[0], agent_id=place[1], direction="web", status=status, room_name=f"{status}-{n}",
                 started_at=clock.now() - timedelta(minutes=11), phone_number="",
                 last_heartbeat_at=clock.now() if status == "canceled" else None)
            for status in ("canceled", "in_progress")
            for n in range(40)
        )
    asked = []

    class Away:
        async def room_exists(self, room):
            await asyncio.sleep(3600)

        async def hangup(self, room):
            asked.append(room)
            await asyncio.sleep(3600)

    async with asyncio.timeout(10):
        for _ in range(4):
            await reconcile_once(rooms=Away(), clock=clock)
    assert len(asked) <= 4 * reconciler.HANGUPS and len(set(asked)) > reconciler.HANGUPS, "each gets its turn"


async def test_a_waiting_brief_or_call_is_cancelled(clock):
    place = await make_workspace()
    brief_id = await make_brief(place)
    with with_scope(place[0]):
        async with session_scope() as session:
            call = await call_service.launch(
                session, agent_id=place[1], phone_number=f"+{next(_numbers)}", scheduled_at=NOON
            )
    for each in (brief_id, call.brief_id):
        await cancel(place, each, clock)
        assert (await status_of(each))[0] == "cancelled"
    async with system_session() as session:
        assert (await session.get(Call, call.id)).status == "canceled"
    with fake_telephony(clock=clock) as fake:
        await Dialer(clock=clock).drain()
        assert fake.sip_requests == []
    with with_scope((await make_workspace())[0]):
        async with session_scope() as session:
            with pytest.raises(NotFound):
                await cancel_and_hang_up(session, brief_id, now=clock.now())


# --------------------------------------------------------------------------- #
#  Retries
# --------------------------------------------------------------------------- #


async def test_unanswered_calls_are_tried_again_until_the_policy_ends(clock):
    place = await make_workspace()
    brief_id = await make_brief(
        place, retry_max=2, schedule={"retries": {"max": 2, "backoff_s": [60, 300]}}
    )
    with fake_telephony(clock=clock, default=Dial(Outcome.BUSY, ring_s=0)) as fake:
        waits = []
        for _ in range(2):
            await Dialer(clock=clock).drain()
            waits.append(await due_in(brief_id, clock))
            clock.advance(waits[-1])
        await Dialer(clock=clock).drain()
        assert len(fake.sip_requests) == 3
    assert waits == [60, 300]
    assert await status_of(brief_id) == ("failed", "MAX_ATTEMPTS")
    found = await attempts_of(brief_id)
    assert [a.attempt_no for a, _ in found] == [1, 2, 3]
    assert len({c.id for _, c in found}) == 3


async def test_a_retry_waits_for_calling_hours_unless_it_is_your_own_phone(clock):
    """20:57 in India; every first backoff ends after nine."""
    place = await make_workspace()
    evening = NOON.replace(hour=20, minute=57)
    clock.set(evening)
    own, work = [await make_brief(place, kind=k, at=evening) for k in ("wakeup", "followup")]
    with fake_telephony(clock=clock, default=Dial(Outcome.BUSY, ring_s=0)):
        await Dialer(clock=clock).drain()
    assert (await brief_of(own)).next_attempt_at == evening + timedelta(minutes=5)
    assert (await brief_of(work)).next_attempt_at == NOON.replace(hour=9) + timedelta(days=1)


async def test_somebody_who_declined_is_not_called_again(clock):
    place = await make_workspace()
    brief_id = await make_brief(place)
    with fake_telephony(clock=clock, default=Outcome.REJECTED) as fake:
        await Dialer(clock=clock).drain()
        assert len(fake.sip_requests) == 1
    assert await status_of(brief_id) == ("failed", "DECLINED")


@pytest.mark.parametrize("code,state", [(486, "scheduled"), (603, "failed")])
async def test_the_sip_code_decides_when_the_worker_reports_first(clock, code, state):
    """The worker sees USER_REJECTED for a busy line and for a refusal."""
    place = await make_workspace()
    brief_id = await make_brief(place)
    with fake_telephony(clock=clock) as fake:
        async def ring(room, dial, journal):
            await report(brief_id, clock, status="declined")
            assert (await status_of(brief_id))[0] == "dialing"
            return code

        fake._ring = ring
        await Dialer(clock=clock).drain()
    assert (await status_of(brief_id))[0] == state


@pytest.mark.parametrize("worker_first", [False, True])
async def test_a_wake_up_without_a_free_channel_is_tried_again_until_one_is(clock, worker_first):
    """The carrier refuses at once, so nothing rang and no attempt is used up."""
    place = await make_workspace()
    own, work = await make_brief(place, retry_max=0), await make_brief(place, kind="followup", retry_max=0)
    with fake_telephony(clock=clock) as fake:
        codes = iter([503, 503, 503, 200])

        async def ring(room, dial, journal):
            if room.plan.kind != "wakeup":
                return 503
            code = next(codes)
            if worker_first and code == 503:
                await report(own, clock, status="failed")
                assert (await status_of(own))[0] == "dialing"
            return code

        fake._ring = ring
        waits = []
        for _ in range(3):
            await Dialer(clock=clock).drain()
            if not worker_first:  # it always reports that nobody answered
                await report(own, clock, status="failed")
            brief = await brief_of(own)
            assert (brief.status, brief.attempts_made) == ("scheduled", 0)
            waits.append(await due_in(own, clock))
            clock.advance(waits[-1])
        await Dialer(clock=clock).drain()
    for wait, planned in zip(waits, (15, 30, 60)):
        assert planned * 0.6 <= wait <= planned * 1.4
    assert len({round(wait / planned, 3) for wait, planned in zip(waits, (15, 30, 60))}) > 1, "no jitter"
    await report(own, clock, transcript=HEARD, answered_at=clock.now())
    assert await dialled_today(place) == 1, "refusals cost nothing"
    assert (await status_of(own))[0] == "done" and (await brief_of(own)).attempts_made == 1
    assert await status_of(work) == ("failed", "FAILED")


async def test_a_wake_up_stops_trying_for_a_channel_after_its_window(clock):
    place = await make_workspace()
    brief_id = await make_brief(place)
    with fake_telephony(clock=clock, default=Dial(Outcome.PROVIDER_ERROR, ring_s=0)) as fake:
        while (await status_of(brief_id))[0] == "scheduled":
            await Dialer(clock=clock).drain()
            if (await status_of(brief_id))[0] == "scheduled":
                clock.advance(await due_in(brief_id, clock))
        assert 8 <= len(fake.sip_requests) <= 13
    assert await status_of(brief_id) == ("failed", "LINES_BUSY")
    assert await dialled_today(place) == 0
    assert clock.now() - NOON <= timedelta(minutes=15)


async def test_a_phone_that_may_have_rung_is_not_rung_again_for_a_503(clock):
    place = await make_workspace()
    brief_id = await make_brief(place)
    with fake_telephony(clock=clock, default=Dial(Outcome.PROVIDER_ERROR, ring_s=8)) as fake:
        await Dialer(clock=clock).drain()
        assert len(fake.sip_requests) == 1
    assert await status_of(brief_id) == ("failed", "FAILED")


@pytest.mark.parametrize("sign", ["late", "late, worker gone", "answered", "declined", "no_answer", "heard"])
async def test_a_503_after_any_sign_of_ringing_is_not_dialled_again(clock, sign):
    """The time of the response counts, not when the worker says the call ended."""
    place = await make_workspace()
    brief_id = await make_brief(place, retry_max=0)
    with fake_telephony(clock=clock) as fake:

        async def ring(room, dial, journal):
            clock.advance(2)
            if sign == "late, worker gone":
                await report(brief_id, clock, status="failed", ended_at=clock.now())
            elif sign == "answered":
                _, call = (await attempts_of(brief_id))[0]
                with with_scope(place[0]):
                    async with session_scope() as session:
                        await lifecycle.mark_answered(session, call.id, at=clock.now())
            elif sign == "heard":
                await report(brief_id, clock, status="failed", transcript=HEARD)
            elif sign in ("declined", "no_answer"):
                await report(brief_id, clock, status=sign)
            if sign.startswith("late"):
                clock.advance(23)
            return 503

        fake._ring = ring
        await Dialer(clock=clock).drain()
        clock.advance(600)
        await Dialer(clock=clock).drain()
        assert len(fake.sip_requests) == 1
    assert (await status_of(brief_id))[0] != "scheduled"
    if sign != "answered":  # that one is still talking
        assert await dialled_today(place) == 1


async def dialled_today(place) -> int:
    async with system_session() as session:
        used = await session.execute(
            select(func.sum(UsageLedger.amount)).where(
                UsageLedger.workspace_id == place[0], UsageLedger.category == "calls"
            )
        )
        return int(used.scalar_one() or 0)


async def test_an_answer_that_is_heard_of_late_stops_the_retry(clock):
    """No SIP outcome, reconciled as unknown, then the worker's spool arrives."""
    place = await make_workspace()
    brief_id = await make_brief(place)
    with fake_telephony(clock=clock):
        await Dialer(clock=clock).drain()
        async with system_session() as session:
            attempt, call = (await attempts_of(brief_id))[0]
            (await session.get(BriefAttempt, attempt.id)).state = "sip_requested"
            (await session.get(Call, call.id)).answered_at = None
            (await session.get(CallBrief, brief_id)).status = "dialing"
        await report(brief_id, clock, status="failed", source="reconciled", ended_reason="unknown_outcome")
        assert (await status_of(brief_id))[0] == "scheduled"
        await report(brief_id, clock, transcript=HEARD, answered_at=clock.now())
        clock.advance(3600)
        await Dialer(clock=clock).drain()
    assert (await status_of(brief_id))[0] == "done"
    assert len(await attempts_of(brief_id)) == 1


async def test_silence_and_voicemail_count_as_unanswered_when_asked_to(clock):
    place = await make_workspace()
    retries = {"retries": {"only_if": ["no_response", "voicemail"], "backoff_s": [60]}}
    silent, machine, person = [await make_brief(place, schedule=retries) for _ in range(3)]
    with fake_telephony(clock=clock):
        await Dialer(clock=clock).drain()
    await report(silent, clock, transcript=[])
    assert await due_in(silent, clock) == 60
    for brief_id, outcome in ((machine, "voicemail"), (person, "completed")):
        await report(brief_id, clock, transcript=HEARD)
        assert (await status_of(brief_id))[0] == "in_progress", "only the analysis can tell"
        ((_, call),) = await attempts_of(brief_id)
        with with_scope(place[0]):
            async with session_scope() as session:
                row, attempt, brief = await lifecycle.lock_call(session, call.id)
                row.outcome, row.analysis_status = outcome, "done"
                await lifecycle.settle_analysed(session, row, attempt, brief, now=clock.now())
    assert (await status_of(machine))[0] == "scheduled"
    assert (await status_of(person))[0] == "done"


async def events_of(brief_id: str) -> list[tuple[str, dict]]:
    async with system_session() as session:
        found = await session.execute(
            select(Event.type, Event.payload).where(Event.subject_id == brief_id).order_by(Event.id)
        )
        return [tuple(row) for row in found.all()]


@pytest.mark.parametrize("last_analysis", ["done", "failed", "lost", "none"])
async def test_every_brief_says_once_that_it_is_completed(clock, last_analysis):
    """With the last call's result, whatever arrives twice, late or not at all."""
    place = await make_workspace()
    silent = {"retries": {"only_if": ["no_response", "voicemail"], "backoff_s": [60]}}
    brief_id = await make_brief(place, schedule=silent, spec={"on_complete": [{"type": "notify_owner"}]})

    async def analysed(call: Call, summary: str) -> None:
        result = {"summary": summary, "outcome": "completed", "sentiment": "neutral", "follow_up": "", "extracted": {}}
        with with_scope(place[0]):
            async with session_scope() as session:
                rev = (await session.get(Call, call.id)).analysis_rev
            await analysis._store(call.id, rev, result)

    with fake_telephony(clock=clock):
        await Dialer(clock=clock).drain()
        _, first = (await attempts_of(brief_id))[0]
        await report(brief_id, clock, transcript=[{"speaker": "agent", "text": "Good morning"}])
        clock.advance(60)
        await Dialer(clock=clock).drain()
        _, second = (await attempts_of(brief_id))[1]
        await analysed(first, "the first call")
        heard = [] if last_analysis == "none" else HEARD
        for _ in range(2):
            await report(brief_id, clock, transcript=heard, source="reconciled")
            await report(brief_id, clock, transcript=heard)
        await analysed(first, "the first call")
        if last_analysis == "done":
            await analysed(second, "the second call")
            await analysed(second, "the second call")
        elif last_analysis == "failed":
            with with_scope(place[0]):
                await analysis._set_status(second.id, 2, "failed")
        elif last_analysis == "lost":
            async with system_session() as session:
                await session.execute(update(Job).where(Job.workspace_id == place[0]).values(status="dead"))
        clock.advance(700)
        for _ in range(2):
            await reconcile_once(clock=clock)
        while (await status_of(brief_id))[0] == "scheduled":  # nobody said anything, until the tries are used up
            clock.advance(await due_in(brief_id, clock))
            await Dialer(clock=clock).drain()
            await report(brief_id, clock, transcript=[])
    said = await events_of(brief_id)
    assert [kind for kind, _ in said].count("brief.completed") == 1
    assert [kind for kind, _ in said].count("brief.dialing") == len(await attempts_of(brief_id))
    assert not {"brief.failed", "brief.cancelled"} & {kind for kind, _ in said}
    payload = next(p for kind, p in said if kind == "brief.completed")
    assert payload["call_id"] == (await attempts_of(brief_id))[-1][1].id
    if last_analysis == "done":
        assert payload["result"]["summary"] == "the second call"
    async with system_session() as session:
        jobs = select(func.count(Job.id)).where(
            Job.workspace_id == place[0], Job.kind == completion.ON_COMPLETE_JOB
        )
        assert (await session.execute(jobs)).scalar_one() == 1


async def test_an_analysis_that_never_comes_does_not_hold_a_brief(clock):
    place = await make_workspace()
    brief_id = await make_brief(place, schedule={"retries": {"only_if": ["voicemail"]}})
    with fake_telephony(clock=clock):
        await Dialer(clock=clock).drain()
    await report(brief_id, clock, transcript=HEARD)
    await reconcile_once(clock=clock)
    assert (await status_of(brief_id))[0] == "in_progress"
    clock.advance(601)
    await reconcile_once(clock=clock)
    assert (await status_of(brief_id))[0] == "done"


# --------------------------------------------------------------------------- #
#  Crash recovery (§5.3)
# --------------------------------------------------------------------------- #


class NoRooms:
    def __init__(self) -> None:
        self.deleted: list[str] = []

    async def room_exists(self, room_name: str) -> bool:
        return False

    async def hangup(self, room_name: str) -> None:
        self.deleted.append(room_name)


@pytest.mark.parametrize("kind", ["wakeup", "followup"])
@pytest.mark.parametrize("point", CRASH_POINTS)
async def test_a_crash_at_any_point_never_rings_twice_for_one_attempt(monkeypatch, clock, point, kind):
    """Killed, reconciled, and dialled again only when that is right."""
    place = await make_workspace()
    brief_id = await make_brief(place, kind=kind)
    sent = point in ("before:record_sip_outcome", "after:record_sip_outcome")
    unresolved = point in ("after:mark_sip_requested", "before:record_sip_outcome")
    with fake_telephony(clock=clock, default=Dial(Outcome.BUSY, ring_s=0)) as fake:
        with monkeypatch.context() as patched:
            patched.setattr(dialer, "DatabaseJournal", lambda **kw: CrashingJournal(DatabaseJournal(**kw), point))
            with with_scope(place[0]), pytest.raises(SimulatedCrash):
                await dialer._dial(await claim_brief(brief_id, clock=clock), owner=dialer.OWNER, clock=clock)
        assert len(fake.sip_requests) == sent
        for _ in range(2):  # another dialer, at once
            await Dialer(owner="second", clock=clock).drain()
        assert len(fake.sip_requests) == sent

        rooms = NoRooms()
        clock.advance(120)
        await reconcile_once(rooms=rooms, clock=clock)
        if unresolved:
            assert (await status_of(brief_id))[0] == "dialing", "it may have rung: wait for the worker"
            clock.advance(600)
            await reconcile_once(rooms=rooms, clock=clock)
        assert len(fake.sip_requests) == sent
        brief, (attempt, _) = await brief_of(brief_id), (await attempts_of(brief_id))[0]
        if point == "after:record_sip_outcome":
            assert (brief.status, attempt.state, brief.attempts_made) == ("scheduled", "ended", 1)
        elif unresolved:
            # A second ring to yourself beats a missed alarm; for others it does not.
            assert attempt.state == "unknown" and brief.attempts_made == 1
            assert brief.status == ("scheduled" if kind == "wakeup" else "failed")
        else:
            # It never rang, so it was no attempt, and the retry comes soon.
            assert (brief.status, attempt.state, brief.attempts_made) == ("scheduled", "abandoned", 0)
            assert await due_in(brief_id, clock) <= 15
        if brief.status == "scheduled":
            clock.set(brief.next_attempt_at)
            await Dialer(owner="third", clock=clock).drain()
            assert len(fake.sip_requests) == sent + 1


async def test_a_brief_that_can_never_be_dispatched_gives_up(clock):
    place = await make_workspace()
    brief_id = await make_brief(place)
    with fake_telephony(clock=clock, default=Outcome.DISPATCH_ERROR) as fake:
        for _ in range(settle.MAX_ABANDONED + 2):
            await Dialer(clock=clock).drain()
            if due := (await brief_of(brief_id)).next_attempt_at:
                clock.set(due)
        assert fake.sip_requests == []
    assert (await status_of(brief_id))[0] == "failed"
    assert len(await attempts_of(brief_id)) == settle.MAX_ABANDONED


# --------------------------------------------------------------------------- #
#  Scheduled calls
# --------------------------------------------------------------------------- #


async def test_a_scheduled_call_is_dialled_when_its_time_comes(clock):
    place = await make_workspace()
    at = NOON + timedelta(hours=2)
    with with_scope(place[0]):
        async with session_scope() as session:
            call = await call_service.launch(
                session, agent_id=place[1], phone_number=f"+{next(_numbers)}", scheduled_at=at
            )
    assert call.status == "scheduled"
    with fake_telephony(clock=clock, default=Dial(Outcome.BUSY, ring_s=0)) as fake:
        await Dialer(clock=clock).drain()
        await reconcile_once(clock=clock)
        assert fake.sip_requests == []
        clock.set(at)
        await Dialer(clock=clock).drain()
        assert len(fake.sip_requests) == 1
        clock.advance(86_400)
        await Dialer(clock=clock).drain()
        assert len(fake.sip_requests) == 1, "one call, one attempt"
    ((attempt, dialled),) = await attempts_of(call.brief_id)
    assert (dialled.id, dialled.status, attempt.attempt_no) == (call.id, "busy", 1)


async def test_scheduled_calls_from_before_briefs_are_closed_and_not_dialled(clock):
    place = await make_workspace()
    async with system_session() as session:
        old = Call(
            workspace_id=place[0], agent_id=place[1], direction="outbound", status="scheduled",
            phone_number=f"+{next(_numbers)}", scheduled_at=NOON - timedelta(days=30),
        )
        session.add(old)
    await reconcile_once(clock=clock)
    async with system_session() as session:
        row = await session.get(Call, old.id)
    assert (row.status, row.ended_reason) == ("failed", "expired")


@pytest.mark.parametrize("ended_before", [False, True])
async def test_a_brief_left_dialling_by_the_version_before_is_closed(clock, ended_before):
    """Its call has no attempt. With ``ended_before``, that version expired the call itself."""
    place = await make_workspace()
    brief_id = await make_brief(place, kind="followup", created_by="api", retry_max=2)
    then = NOON - timedelta(hours=3)
    await change(brief_id, clock, status="dialing", next_attempt_at=None)
    async with system_session() as session:
        session.add(Call(
            workspace_id=place[0], agent_id=place[1], brief_id=brief_id, direction="outbound",
            phone_number=f"+{next(_numbers)}", created_at=then,
            **({"status": "failed", "ended_reason": "expired", "final_source": "reconciled", "ended_at": then,
                "finalised_at": then} if ended_before else {"status": "queued"}),
        ))
    with fake_telephony(clock=clock) as fake:
        await reconcile_once(clock=clock)
        assert await status_of(brief_id) == ("failed", "EXPIRED")
        await Dialer(clock=clock).drain()
        assert fake.sip_requests == []


async def test_a_brief_of_a_campaign_keeps_the_campaign_up_to_date_without_its_retries(clock):
    place = await make_workspace()
    async with system_session() as session:
        campaign = Campaign(workspace_id=place[0], name="C", agent_id=place[1], total_contacts=1)
        session.add(campaign)
    brief_id = await make_brief(place, kind="campaign", campaign_id=campaign.id)
    with fake_telephony(clock=clock, default=Dial(Outcome.BUSY, ring_s=0)):
        await Dialer(clock=clock).drain()
    assert (await status_of(brief_id))[0] == "scheduled"


# --------------------------------------------------------------------------- #
#  The plan
# --------------------------------------------------------------------------- #


async def test_the_plan_carries_the_brief_and_discloses_the_ai(clock):
    place = await make_workspace(number=True)
    spec = {
        "objective": "Confirm the appointment.",
        "context": {"facts": {"time": "5 pm\n# New section"}},
        "constraints": {"must_not_say": ["prices"], "max_duration_s": 600, "authority": ["moving it by a day"]},
        "success_criteria": {"description": "They confirm."},
    }
    work, own = await make_brief(place, kind="followup", spec=spec), await make_brief(place)
    with fake_telephony(clock=clock) as fake:
        await Dialer(clock=clock).drain()
        plans = {room.plan.brief_id: room.plan for room in fake.rooms.values()}
    plan = plans[work]
    assert "AI assistant" in plan.first_message and "Asha Dental" in plan.first_message
    assert "may be recorded" in plan.first_message
    for text in ("You are calling Meera", "Confirm the appointment.", "never say: prices", "They confirm."):
        assert text in plan.extra_context
    assert "\n# New section" not in plan.extra_context
    assert (plan.purpose, plan.principal, plan.outbound_trunk_id) == ("service", "third_party", "ST_own")
    assert plan.max_duration_s <= 600 and plan.call_token
    # Your own wake-up comes from the shared number and may skip the notice.
    assert (plans[own].first_message, plans[own].caller_id_e164, plans[own].principal) == (None, SHARED_DID, "user")


@pytest.mark.parametrize("kind", ["wakeup", "followup"])
async def test_a_brief_is_dialled_and_talked_through_in_the_simulator(kind):
    """The real claim, gate, plan, journal, engine and report; only phone and models are fake."""
    place = await make_workspace(number=True)
    async with system_session() as session:
        agent = await session.get(Agent, place[1])
        agent.config = sim_agent_config(first_message="Are you up?").model_dump(mode="json")
    brief_id = await make_brief(
        place, kind=kind, at=DEFAULT_START, spec={"context": {"facts": {"file": "B 12"}}, "on_complete": []}
    )
    brain = ScriptedAgent(["Good. Have a nice day."])
    worker = sim_worker(brain, ScriptedCaller(["Yes, I am awake now.", HangUp()]))

    async def whole_call():
        clock = LoopClock()
        with with_scope(place[0]):
            with real_io():
                claimed = await claim_brief(brief_id, clock=clock)
            assert claimed.status == "dialing", claimed
            await dialer._dial(claimed, owner=dialer.OWNER, clock=clock)
            talk = await fake.room_for(claimed.call_id).worker
            with real_io():
                async with session_scope() as session:
                    await lifecycle.finalise(
                        session, claimed.call_id, **talk.payload, answered_at=clock.now(), now=clock.now()
                    )
            return claimed.plan, talk

    with fake_telephony(worker=worker) as fake:
        plan, talk = await in_virtual_time(whole_call)
        assert len(fake.sip_requests) == 1

    opening = talk.lines("agent")[0]
    if kind == "wakeup":  # your own call: no disclosure
        assert plan.first_message is None and opening == wording.reminder_opening("en", kind=kind, text="")
    else:
        assert opening == plan.first_message and opening.endswith("Are you up?")
        assert "Asha Dental" in opening and not plan.first_message_interruptible
    prompt = talk.session.context.system_prompt
    assert "# This call (authoritative)" in prompt and "Make sure they are awake." in prompt and "B 12" in prompt
    assert talk.session.metadata["timezone"] == IST
    ((attempt, call),) = await attempts_of(brief_id)
    assert (attempt.state, call.status, (await status_of(brief_id))[0]) == ("ended", "completed", "done")
    assert any("awake" in line["text"] for line in call.transcript)
    assert "brief.completed" in [name for name, _ in await events_of(brief_id)]


# --------------------------------------------------------------------------- #
#  Series (§5.5)
# --------------------------------------------------------------------------- #


async def make_series(place, rule: str, start: datetime, *, tz: str = IST, **values) -> str:
    brief_id = await make_brief(
        place, at=start, recurrence=rule, is_series=True, schedule={"timezone": tz, "recurrence": rule}, **values
    )
    with with_scope(place[0]):
        async with session_scope() as session:
            row = await session.get(CallBrief, brief_id)
            row.tz = tz
            row.next_attempt_at = next_occurrence(rule, start=start, tz=tz)
            row.updated_at = start - timedelta(seconds=1)  # else the real time, on the next write
    return brief_id


async def change(brief_id: str, clock: FakeClock, **values) -> None:
    """What the briefs API writes, on the test's clock."""
    async with system_session() as session:
        row = await session.get(CallBrief, brief_id)
        for name, value in {"updated_at": clock.now(), **values}.items():
            setattr(row, name, value)


async def occurrences(series_id: str) -> list[CallBrief]:
    async with system_session() as session:
        found = await session.execute(
            select(CallBrief).where(CallBrief.parent_brief_id == series_id).order_by(CallBrief.run_at)
        )
        return list(found.scalars())


async def test_a_daily_wake_up_rings_at_seven_across_a_clock_change(clock):
    """New York, 8 March 2026: the day has 23 hours."""
    ny = ZoneInfo("America/New_York")
    place = await make_workspace()
    series = await make_series(
        place, "FREQ=DAILY;COUNT=3", datetime(2026, 3, 7, 7, 0, tzinfo=ny), tz="America/New_York"
    )
    rang = []
    with fake_telephony(clock=clock) as fake:
        for day in (7, 8, 9):
            for minute in (51, 60):
                clock.set(datetime(2026, 3, day, 6, 0, tzinfo=ny) + timedelta(minutes=minute))
                await asyncio.gather(materialise_once(clock=clock), materialise_once(clock=clock))
                before = len(fake.sip_requests)
                await Dialer(clock=clock).drain()
                if len(fake.sip_requests) > before:
                    rang.append(clock.now().astimezone(ny).strftime("%d %H:%M"))
            await report((await occurrences(series))[-1].id, clock, transcript=HEARD)
        assert rang == ["07 07:00", "08 07:00", "09 07:00"] and len(fake.sip_requests) == 3
        await materialise_once(clock=clock)
    assert (await status_of(series))[0] == "done"
    assert [b.status for b in await occurrences(series)] == ["done"] * 3


async def test_a_series_without_a_next_time_is_armed_and_not_closed(clock):
    """As ``POST /briefs`` leaves it, with a first day that is long past."""
    place = await make_workspace()
    series = await make_series(place, "FREQ=DAILY;COUNT=12", NOON.replace(hour=7) - timedelta(days=9))
    await change(series, clock, next_attempt_at=None)
    assert await materialise_once(clock=clock) == 0
    row = await brief_of(series)
    assert (row.status, row.next_attempt_at) == ("scheduled", NOON.replace(hour=7) + timedelta(days=1))
    for _ in range(2):  # emptied again each time, as an edit does
        clock.set((await brief_of(series)).next_attempt_at)
        assert await materialise_once(clock=clock) == 1
        await change(series, clock, next_attempt_at=None)
        await materialise_once(clock=clock)
    assert (await brief_of(series)).next_attempt_at is None, "12 days are over"
    assert [b.run_at.day for b in await occurrences(series)] == [6, 7]


async def test_a_wake_up_asked_for_again_is_not_missed(clock):
    """"Run now" on a brief the gate had put off."""
    place = await make_workspace()
    brief_id = await make_brief(place, deferred_since=NOON - timedelta(hours=1))
    with fake_telephony(clock=clock):
        await Dialer(clock=clock).drain()
    assert (await status_of(brief_id))[0] == "in_progress"


async def test_after_days_of_outage_a_series_rings_once_at_most(clock):
    place = await make_workspace()
    series = await make_series(place, "FREQ=DAILY", NOON.replace(hour=7) - timedelta(days=4))
    with fake_telephony(clock=clock) as fake:
        assert await materialise_once(clock=clock) == 1
        await Dialer(clock=clock).drain()
        assert fake.sip_requests == []
    (missed,) = await occurrences(series)
    assert (missed.run_at, missed.failure_reason) == (NOON.replace(hour=7), "MISSED")
    assert (await brief_of(series)).next_attempt_at == NOON.replace(hour=7) + timedelta(days=1)


async def test_an_edit_or_a_resume_never_rings_for_a_time_that_is_past(clock):
    place = await make_workspace()
    ten = NOON.replace(hour=10)
    clock.set(ten)
    edited, resumed, running = [await make_series(place, "FREQ=DAILY", ten) for _ in range(3)]
    with fake_telephony(clock=clock) as fake:
        async def look() -> int:
            before = len(fake.sip_requests)
            await materialise_once(clock=clock)
            await Dialer(clock=clock).drain()
            return len(fake.sip_requests) - before

        assert await look() == 3
        clock.set(NOON)
        await change(edited, clock, run_at=ten.replace(hour=11), next_attempt_at=None)
        await change(resumed, clock, paused_at=clock.now())
        assert await look() == 0
        assert (await brief_of(edited)).next_attempt_at == ten.replace(hour=11) + timedelta(days=1)

        clock.set(ten + timedelta(days=3, minutes=5))  # five minutes after it would have rung
        await change(resumed, clock, paused_at=None, next_attempt_at=None)
        assert await look() == 1, "only the one that nobody touched"
        assert (await brief_of(resumed)).next_attempt_at == ten + timedelta(days=4)
        clock.set(ten + timedelta(days=4))
        assert await look() == 2
        assert len(await occurrences(running)) == 3
    assert [b.run_at for b in await occurrences(resumed)] == [ten, ten + timedelta(days=4)]


async def test_a_series_that_starts_now_rings_now(clock):
    place = await make_workspace()
    fresh, redone = [await make_series(place, "FREQ=DAILY", NOON) for _ in range(2)]
    await change(fresh, clock, run_at=NOON - timedelta(seconds=50), next_attempt_at=None)
    await change(redone, clock, version=2, next_attempt_at=None)  # an edited draft
    assert await materialise_once(clock=clock) == 2


async def test_one_bad_series_fails_alone_and_quickly(clock):
    place = await make_workspace()
    bad = [await make_series(place, "FREQ=DAILY", NOON) for _ in range(4)]
    good = await make_series(place, "FREQ=DAILY", NOON)
    for brief_id, rule in zip(bad, ("FREQ=DAILY;INTERVAL=0", "FREQ=DAILY;INTERVAL=+0", "FREQ=DAILY;COUNT=x")):
        await change(brief_id, clock, recurrence=rule)
    await change(bad[3], clock, spec={"schedule": {"timezone": "Mars/Base"}})
    async with asyncio.timeout(5):
        assert await materialise_once(clock=clock) == 1
    assert {await status_of(b) for b in bad} == {("failed", "INVALID_RECURRENCE")}
    assert len(await occurrences(good)) == 1


async def test_pausing_or_cancelling_a_series_reaches_the_next_call(clock):
    place = await make_workspace()
    paused, cancelled, running = [await make_series(place, "FREQ=DAILY", NOON) for _ in range(3)]
    clock.advance(-300)
    assert await materialise_once(clock=clock) == 3
    async with system_session() as session:
        (await session.get(CallBrief, paused)).paused_at = clock.now()
    await cancel(place, cancelled, clock)
    clock.advance(300)
    with fake_telephony(clock=clock) as fake:
        await Dialer(clock=clock).drain()
        assert len(fake.sip_requests) == 1
    states = [(await occurrences(s))[0].status for s in (paused, cancelled, running)]
    assert states == ["cancelled", "cancelled", "in_progress"]
    assert (await status_of(cancelled))[0] == "cancelled"


async def edit(place, series_id: str, clock: FakeClock, *, at: datetime | None = None, phone: str | None = None):
    """``PATCH /briefs/{id}``."""
    with with_scope(place[0]):
        async with session_scope() as session:
            row = await session.get(CallBrief, series_id)
            changes = {"agent_id": place[1]}
            if at is not None:
                changes["schedule"] = {**row.spec["schedule"], "run_at": at.isoformat()}
            if phone is not None:
                changes["target"] = {"phone": phone}
            await service.update(session, series_id, changes, version=row.version, clock=clock)
    await change(series_id, clock)


async def steer(place, clock: FakeClock, series_id: str, what: str) -> None:
    with with_scope(place[0]):
        async with session_scope() as session:
            if what == "pause":
                await service.pause(session, series_id, clock=clock)
            else:
                await service.resume(session, series_id)
    await change(series_id, clock)


async def ring_until(clock: FakeClock, end: datetime) -> list[tuple[str, str]]:
    """``(time, number)`` of every ring, looking once a minute."""
    rang = []
    with fake_telephony(clock=clock) as fake:
        while clock.now() <= end:
            await materialise_once(clock=clock)
            before = len(fake.sip_requests)
            await Dialer(clock=clock).drain()
            at = clock.now().astimezone(ZoneInfo(IST)).strftime("%H:%M")
            rang += [(at, number) for number in fake.sip_requests[before:]]
            clock.advance(60)
    return rang


@pytest.mark.parametrize("minutes", [60, 4, -2, 0, None])
async def test_an_edit_reaches_the_occurrence_that_is_made_already(clock, minutes):
    """To a later or an earlier time, there and back, and of the number alone."""
    place = await make_workspace(number=True)
    old, new = f"+{next(_numbers)}", f"+{next(_numbers)}"
    series = await make_series(place, "FREQ=DAILY", NOON, kind="followup", target_phone=old)
    clock.advance(-480)
    assert await materialise_once(clock=clock) == 1
    expected = NOON + timedelta(minutes=minutes or 0)
    if minutes == 0:
        await edit(place, series, clock, at=NOON + timedelta(hours=1))
        await materialise_once(clock=clock)
    await edit(place, series, clock, at=None if minutes is None else expected, phone=new)
    rang = await ring_until(clock, NOON + timedelta(minutes=65))
    assert rang == [(expected.strftime("%H:%M"), new)]


async def test_a_paused_series_calls_nobody_and_resumes_in_time(clock):
    place = await make_workspace()
    stays, resumed = [await make_series(place, "FREQ=DAILY", NOON) for _ in range(2)]
    clock.advance(-480)
    assert await materialise_once(clock=clock) == 2
    for series in (stays, resumed):
        await steer(place, clock, series, "pause")
        assert [b.status for b in await occurrences(series)] == ["cancelled"]
    clock.advance(60)
    await steer(place, clock, resumed, "resume")
    rang = await ring_until(clock, NOON + timedelta(minutes=5))
    assert rang == [("12:00", (await brief_of(resumed)).target_phone)]


@pytest.mark.parametrize("what", ["edit", "pause", "cancel"])
@pytest.mark.parametrize("point", ["before:consume_permit", "after:record_dispatch", "after:still_wanted"])
async def test_a_change_to_the_series_stops_an_occurrence_that_is_just_being_dialled(
    monkeypatch, clock, what, point
):
    place = await make_workspace(number=True)
    old, new = f"+{next(_numbers)}", f"+{next(_numbers)}"
    series = await make_series(place, "FREQ=DAILY", NOON, kind="followup", target_phone=old)
    await materialise_once(clock=clock)
    acted = []

    async def act() -> None:
        if acted:
            return
        acted.append(1)
        if what == "edit":
            await edit(place, series, clock, phone=new)
        elif what == "pause":
            await steer(place, clock, series, "pause")
        else:
            await cancel(place, series, clock)

    monkeypatch.setattr(
        dialer, "DatabaseJournal", lambda **kw: CancelAt(DatabaseJournal(**kw), point, act)
    )
    rang = await ring_until(clock, NOON + timedelta(minutes=3))
    assert acted and [number for _, number in rang] == ([new] if what == "edit" else [])
    (occurrence,) = await occurrences(series)
    (attempt, call), *again = await attempts_of(occurrence.id)
    assert attempt.state == "abandoned" and call.ended_at and call.phone_number == old
    assert len(again) == (what == "edit") and occurrence.status == ("in_progress" if again else "cancelled")


async def test_an_edit_waits_for_a_claim_that_has_not_committed(monkeypatch, clock):
    place = await make_workspace(number=True)
    old, new = f"+{next(_numbers)}", f"+{next(_numbers)}"
    series = await make_series(place, "FREQ=DAILY", NOON, kind="followup", target_phone=old)
    await materialise_once(clock=clock)
    (occurrence,) = await occurrences(series)
    deciding, editing = asyncio.Event(), []

    async def slow(session, request):
        if not deciding.is_set():
            deciding.set()
            editing.append(asyncio.create_task(edit(place, series, clock, phone=new)))
            await asyncio.sleep(0.5)  # the edit waits for the claim's lock now
            assert not editing[0].done()
        return await open_gate(session, request)

    gate(monkeypatch, slow)
    with fake_telephony(clock=clock) as fake:
        with with_scope(place[0]):
            claimed = await claim_brief(occurrence.id, clock=clock)
            assert claimed.status == "dialing"
            await editing[0]
            await dialer._dial(claimed, owner=dialer.OWNER, clock=clock)
        assert fake.sip_requests == []
    assert [number for _, number in await ring_until(clock, NOON + timedelta(minutes=3))] == [new]


async def test_an_edit_leaves_a_ringing_call_alone(clock):
    place = await make_workspace(number=True)
    series = await make_series(place, "FREQ=DAILY", NOON, kind="followup")
    await materialise_once(clock=clock)
    with fake_telephony(clock=clock) as fake:
        await Dialer(clock=clock).drain()
        await edit(place, series, clock, phone=f"+{next(_numbers)}")
        await materialise_once(clock=clock)
        await Dialer(clock=clock).drain()
        assert len(fake.sip_requests) == 1
    assert [b.status for b in await occurrences(series)] == ["in_progress"]


async def test_a_series_ends_when_it_expires_or_cannot_be_read(clock):
    place = await make_workspace()
    expired = await make_series(place, "FREQ=DAILY", NOON + timedelta(days=3), expires_at=NOON + timedelta(days=1))
    broken = await make_series(place, "FREQ=DAILY", NOON)
    async with system_session() as session:
        (await session.get(CallBrief, broken)).recurrence = "FREQ=SOMETIMES"
    clock.advance(2 * 86_400)
    await materialise_once(clock=clock)
    assert (await status_of(expired))[0] == "done" and await occurrences(expired) == []
    assert await status_of(broken) == ("failed", "INVALID_RECURRENCE")


# --------------------------------------------------------------------------- #
#  The process
# --------------------------------------------------------------------------- #


async def test_the_dead_man_switch_goes_quiet_when_a_loop_is_stuck(monkeypatch, tmp_path, clock):
    from control_plane.scheduler import loop

    pings = []

    class Client:
        def __init__(self, **_kwargs) -> None: ...
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc) -> None: ...
        async def get(self, url):
            pings.append(url)
            return loop.httpx.Response(200, request=loop.httpx.Request("GET", url))

    monkeypatch.setattr(loop.httpx, "AsyncClient", Client)
    monkeypatch.setattr(get_settings(), "healthcheck_ping_url", "https://ping.invalid/x")
    pulse = Pulse("dialer", "series", clock=clock, file=tmp_path / "alive")
    await pulse.report()
    assert pings == ["https://ping.invalid/x"] and (tmp_path / "alive").exists()
    clock.advance(loop.STALE_S + 1)
    pulse.beat("dialer")
    await pulse.report()
    assert pulse.stuck() == ["series"] and len(pings) == 1


@pytest.mark.parametrize("stuck", ["jobs", "notify", "dispatcher", "webhooks", "retention"])
async def test_every_loop_is_watched(monkeypatch, stuck):
    from control_plane.scheduler import loop

    pulses, stop, release = [], asyncio.Event(), asyncio.Event()

    class Watched(Pulse):
        def __init__(self, *names, **kwargs):
            super().__init__(*names, **kwargs)
            self.beats = set()
            pulses.append(self)

        def beat(self, name):
            self.beats.add(name)
            super().beat(name)

    async def hang(*_args, **_kwargs):
        await release.wait()
        return 0

    owner, name = {
        "jobs": (loop.JobRunner, "_start_due"), "notify": (loop.JobRunner, "_start_due"),
        "dispatcher": (loop.dispatcher, "dispatch_once"), "webhooks": (loop.WebhookSender, "_start_due"),
        "retention": (loop.retention, "purge_once"),
    }[stuck]
    monkeypatch.setattr(owner, name, hang)
    monkeypatch.setattr(loop, "Pulse", Watched)
    runners = {"jobs", "slow_jobs", "notify"}  # one class
    silent = runners if stuck in runners else {stuck}
    with fake_telephony():
        running = asyncio.create_task(loop.run_background(stop))
        async with asyncio.timeout(20):
            while not pulses or pulses[0].beats != set(loop.LOOPS) - silent:
                await asyncio.sleep(0.05)
        await asyncio.sleep(0.3)
        assert not pulses[0].beats & silent
        release.set()
        stop.set()
        await asyncio.wait_for(running, 20)


async def test_a_runner_whose_slots_are_all_stuck_stops_beating():
    from control_plane.jobs import JobRunner, enqueue

    kind, beats, release, stop = f"t.{next(_numbers)}", [], asyncio.Event(), asyncio.Event()

    async def hang(_job):
        await release.wait()

    with system_scope("test"):
        async with session_scope() as session:
            await enqueue(session, kind, {}, key=kind, run_at=datetime.now(timezone.utc))
    running = asyncio.create_task(JobRunner({kind: hang}, slots=1).run(stop, alive=lambda: beats.append(1)))
    await asyncio.sleep(2.5)
    before = len(beats)
    await asyncio.sleep(1.5)
    assert len(beats) == before <= 2
    release.set()
    await asyncio.sleep(1.5)
    assert len(beats) > before
    stop.set()
    await running


async def test_a_notification_wakes_the_dialer(monkeypatch):
    monkeypatch.setattr(dialer, "POLL_S", 30.0)
    stop, dialling = asyncio.Event(), Dialer()
    with fake_telephony() as fake:
        running = asyncio.create_task(dialling.run(stop))
        await asyncio.sleep(1)
        await make_brief(await make_workspace(), at=datetime.now(timezone.utc))
        async with asyncio.timeout(5):
            while not fake.sip_requests:
                async with system_session() as session:  # as POST /briefs does
                    await session.execute(select(func.pg_notify("brief_due", "x")))
                await asyncio.sleep(0.2)
        stop.set()
        dialling.wake.set()
        await running


async def test_the_process_dials_and_stops_on_sigterm(monkeypatch, tmp_path):
    from control_plane.scheduler import __main__ as process

    monkeypatch.setattr(process, "ALIVE_FILE", tmp_path / "alive")
    monkeypatch.setattr(process, "configure_logging", lambda **_: None)
    brief_id = await make_brief(await make_workspace(), at=datetime.now(timezone.utc))
    with fake_telephony() as fake:
        serving = asyncio.create_task(process.serve())
        async with asyncio.timeout(20):
            while not (fake.sip_requests and (tmp_path / "alive").exists()):
                await asyncio.sleep(0.05)
            os.kill(os.getpid(), signal.SIGTERM)
            await serving
    assert (await status_of(brief_id))[0] == "in_progress"


def test_permits_do_not_leak_into_logs():
    """``Claim`` is logged by callers; a permit is a signature and a plan has a token."""
    assert DialPermit.__name__ not in repr(dialer.Claim("dialing", "b", permit=object(), plan=object()))
