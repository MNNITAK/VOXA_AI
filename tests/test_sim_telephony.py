"""FakeTelephony behind the frozen ``place_call``: journal order, outcomes, crash points."""

from __future__ import annotations

import ast
import asyncio
import os
import uuid
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest  # noqa: E402
from sqlalchemy import select  # noqa: E402

from control_plane.compliance.permit import (  # noqa: E402
    PERMIT_TTL_S,
    AttemptJournal,
    PermitInvalid,
    issue_permit,
)
from control_plane.db.models import DEFAULT_WORKSPACE_ID, Call, ComplianceAudit  # noqa: E402
from control_plane.db.session import init_db, session_scope  # noqa: E402
from control_plane.services import telephony  # noqa: E402
from control_plane.services.telephony import TelephonyError, place_call  # noqa: E402
from control_plane.sim import (  # noqa: E402
    CRASH_POINTS,
    CrashingJournal,
    Dial,
    DialAborted,
    FakeTelephony,
    FakeTelephonyForbidden,
    JournalViolation,
    MemoryJournal,
    Outcome,
    SimulatedCrash,
    fake_telephony,
    run_headless_call,
)
from core.briefs.contract import AttemptState  # noqa: E402
from core.briefs.plan import CallPlan  # noqa: E402
from core.sim import (  # noqa: E402
    PERSONAS,
    HangUp,
    LoopClock,
    ScriptedAgent,
    ScriptedCaller,
    in_virtual_time,
    parse_steps,
    run_virtual,
    sim_agent_config,
)
from core.utils.clock import FakeClock  # noqa: E402

PHONE = "+919800000001"
FULL_DIAL = ["consume_permit", "record_dispatch", "still_wanted", "mark_sip_requested", "record_sip_outcome"]


def make_plan(**overrides) -> CallPlan:
    return CallPlan(
        **{
            "call_id": str(uuid.uuid4()),
            "attempt_id": "attempt-1",
            "workspace_id": DEFAULT_WORKSPACE_ID,
            "purpose": "service",
            "timezone": "Asia/Kolkata",
            "phone": PHONE,
            "agent_config": sim_agent_config().model_dump(mode="json"),
            **overrides,
        }
    )


def attempt(clock, plan: CallPlan | None = None):
    plan = plan or make_plan()
    permit = issue_permit(
        attempt_id=plan.attempt_id, call_id=plan.call_id, phone=plan.phone, now=clock.now()
    )
    return plan, permit, MemoryJournal.for_permit(permit, clock=clock)


# --------------------------------------------------------------------------- #
#  Outcomes
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "outcome,state,status,code",
    [
        (Outcome.ANSWERED, AttemptState.ANSWERED, "answered", 200),
        (Outcome.VOICEMAIL, AttemptState.ANSWERED, "answered", 200),
        (Outcome.BUSY, AttemptState.ENDED, "busy", 486),
        (Outcome.NO_ANSWER, AttemptState.ENDED, "no_answer", 480),
        (Outcome.REJECTED, AttemptState.ENDED, "failed", 603),
        (Outcome.PROVIDER_ERROR, AttemptState.ENDED, "failed", 503),
    ],
)
async def test_outcomes_are_journalled_in_order(outcome, state, status, code):
    clock = FakeClock()
    with fake_telephony(clock=clock) as fake:
        fake.script(PHONE, outcome)
        plan, permit, journal = attempt(clock)
        result = await place_call(permit, plan, journal, clock=clock)

        assert journal.steps == FULL_DIAL
        assert (journal.state, journal.call_status, journal.sip_status_code) == (state, status, code)
        assert journal.sip_call_id == result.sip_call_id and journal.room_name == result.room_name
        assert fake.sip_requests == [PHONE]
        # The room outlives the dial only when somebody is in it.
        assert bool(fake.rooms) == (state is AttemptState.ANSWERED)


async def test_ring_time_passes_on_a_fake_clock():
    clock = FakeClock()
    with fake_telephony(clock=clock, default=Outcome.NO_ANSWER):
        plan, permit, journal = attempt(clock)
        await place_call(permit, plan, journal, clock=clock)
    assert clock.monotonic() == 30


async def test_dispatch_failure_never_reaches_sip():
    clock = FakeClock()
    with fake_telephony(clock=clock, default=Outcome.DISPATCH_ERROR) as fake:
        plan, permit, journal = attempt(clock)
        with pytest.raises(TelephonyError, match="dispatch"):
            await place_call(permit, plan, journal, clock=clock)
        assert journal.state is AttemptState.ABANDONED and fake.sip_requests == []


async def test_scripts_are_per_number_and_in_order():
    clock = FakeClock()
    seen = []
    with fake_telephony(clock=clock) as fake:
        fake.script(PHONE, Outcome.BUSY, Dial(Outcome.NO_ANSWER))
        for _ in range(3):
            plan, permit, journal = attempt(clock)
            await place_call(permit, plan, journal, clock=clock)
            seen.append(journal.call_status)
    assert seen == ["busy", "no_answer", "answered"]


# --------------------------------------------------------------------------- #
#  Permits and cancellation
# --------------------------------------------------------------------------- #


async def test_permits_are_verified_and_single_use():
    clock = FakeClock()
    with fake_telephony(clock=clock) as fake:
        plan, permit, journal = attempt(clock)
        with pytest.raises(PermitInvalid):
            await place_call(replace(permit, phone="+919800000009"), plan, journal, clock=clock)
        assert journal.steps == []

        both = await asyncio.gather(
            *(place_call(permit, plan, journal, clock=clock) for _ in range(2)), return_exceptions=True
        )
        assert sorted(type(r).__name__ for r in both) == ["DialAborted", "DispatchResult"]
        assert fake.sip_requests == [PHONE]

        plan, permit, journal = attempt(clock)
        clock.advance(PERMIT_TTL_S)
        with pytest.raises(PermitInvalid):
            await place_call(permit, plan, journal, clock=clock)
        assert fake.sip_requests == [PHONE]


async def test_cancel_before_and_after_dispatch():
    clock = FakeClock()
    with fake_telephony(clock=clock) as fake:
        plan, permit, journal = attempt(clock)
        journal.cancel()
        with pytest.raises(DialAborted):
            await place_call(permit, plan, journal, clock=clock)
        assert fake.rooms == {}

        plan, permit, journal = attempt(clock)

        async def worker(room):
            await asyncio.Event().wait()

        dispatched = journal.record_dispatch

        async def cancel_after_dispatch(*args):
            await dispatched(*args)
            journal.cancel()

        journal.record_dispatch = cancel_after_dispatch
        fake.staff(plan.call_id, worker)
        result = await place_call(permit, plan, journal, clock=clock)
        assert result.sip_call_id is None and journal.state is AttemptState.ABANDONED
        assert fake.rooms == {} and fake.sip_requests == []


async def test_lost_lease_aborts():
    clock = FakeClock()
    with fake_telephony(clock=clock):
        plan, permit, journal = attempt(clock)
        journal.lease_held = False
        with pytest.raises(DialAborted):
            await place_call(permit, plan, journal, clock=clock)


def test_deleting_the_room_stops_a_ringing_phone():
    async def main():
        clock = LoopClock()
        with fake_telephony() as fake:
            plan, permit, journal = attempt(clock)
            dial = asyncio.create_task(place_call(permit, plan, journal, clock=clock))
            await asyncio.sleep(2)
            await fake.hangup(fake.room_for(plan.call_id).name)
            await dial
            return clock.monotonic() - 1_000, journal

    elapsed, journal = run_virtual(main)
    assert elapsed == pytest.approx(2)
    assert (journal.call_status, journal.sip_status_code) == ("no_answer", 487)


# --------------------------------------------------------------------------- #
#  Crash points
# --------------------------------------------------------------------------- #

#: point → (journal state left behind, did the phone ring, does a room exist)
AFTER_CRASH = {
    "before:consume_permit": (AttemptState.CLAIMED, False, False),
    "after:consume_permit": (AttemptState.DISPATCHING, False, False),
    "before:record_dispatch": (AttemptState.DISPATCHING, False, True),
    "after:record_dispatch": (AttemptState.DISPATCHED, False, True),
    "before:still_wanted": (AttemptState.DISPATCHED, False, True),
    "after:still_wanted": (AttemptState.DISPATCHED, False, True),
    "before:mark_sip_requested": (AttemptState.DISPATCHED, False, True),
    "after:mark_sip_requested": (AttemptState.SIP_REQUESTED, False, True),
    "before:record_sip_outcome": (AttemptState.SIP_REQUESTED, True, True),
    "after:record_sip_outcome": (AttemptState.ANSWERED, True, True),
}


def test_every_crash_point_is_covered():
    assert set(AFTER_CRASH) == set(CRASH_POINTS)


@pytest.mark.parametrize("point", CRASH_POINTS)
async def test_crash_leaves_a_recoverable_journal(point):
    state, rang, room = AFTER_CRASH[point]
    clock = FakeClock()
    with fake_telephony(clock=clock) as fake:
        plan, permit, journal = attempt(clock)
        with pytest.raises(SimulatedCrash, match=point):
            await place_call(permit, plan, CrashingJournal(journal, point), clock=clock)

        assert journal.state is state
        assert (bool(fake.sip_requests), bool(fake.rooms)) == (rang, room)
        # The property recovery relies on: if the phone rang, the journal says so.
        if rang:
            assert journal.state.possibly_dialed

        # A restarted dialer with the same permit: only an unused one may dial.
        if journal.permit_used_at is None:
            await place_call(permit, plan, journal, clock=clock)
        else:
            with pytest.raises(DialAborted):
                await place_call(permit, plan, journal, clock=clock)
        assert len(fake.sip_requests) <= 1


def test_the_worker_survives_a_crashed_dialer():
    """Dialer dies while the phone rings; the call itself goes on (§5.3)."""

    async def main():
        clock = LoopClock()
        talked = []

        async def worker(room):
            await room.answered.wait()
            await asyncio.sleep(20)
            talked.append(room.plan.call_id)

        with fake_telephony(worker=worker) as fake:
            plan, permit, journal = attempt(clock)
            with pytest.raises(SimulatedCrash):
                await place_call(
                    permit, plan, CrashingJournal(journal, "before:record_sip_outcome"), clock=clock
                )
            await fake.room_for(plan.call_id).worker
            return talked == [plan.call_id]

    assert run_virtual(main)


async def test_the_memory_journal_rejects_a_dialer_that_skips_steps():
    permit = issue_permit(attempt_id="a", call_id="c", phone=PHONE)
    journal = MemoryJournal.for_permit(permit)
    assert isinstance(journal, AttemptJournal)
    assert isinstance(CrashingJournal(journal, CRASH_POINTS[0]), AttemptJournal)
    assert await journal.consume_permit(permit)
    with pytest.raises(JournalViolation):
        await journal.mark_sip_requested()
    await journal.record_dispatch("d", "r")
    with pytest.raises(JournalViolation, match="still_wanted"):
        await journal.mark_sip_requested()
    with pytest.raises(JournalViolation):
        await journal.record_sip_outcome(
            answered=True, sip_call_id=None, call_status="answered", sip_status_code=200
        )


# --------------------------------------------------------------------------- #
#  Never in production, never around the gate
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "settings",
    [
        SimpleNamespace(is_production=True, fake_telephony=True),
        SimpleNamespace(is_production=False, fake_telephony=False),
    ],
)
async def test_the_fake_backend_refuses_outside_simulation(monkeypatch, settings):
    from control_plane.sim import telephony as sim_telephony

    clock = FakeClock()
    plan, permit, journal = attempt(clock)
    backend = FakeTelephony(clock=clock)
    monkeypatch.setattr(sim_telephony, "get_settings", lambda: settings)
    with pytest.raises(FakeTelephonyForbidden):
        FakeTelephony()
    with pytest.raises(FakeTelephonyForbidden):
        await backend.place_call(permit, plan, journal)
    assert journal.steps == []


def test_registration_is_scoped():
    before = telephony._backends.get("fake")
    with fake_telephony() as fake:
        assert telephony.get_dial_backend() is fake
    assert telephony._backends.get("fake") is before


def test_the_simulator_dials_only_through_place_call():
    """No module here calls a backend directly, so the permit check cannot be skipped."""
    package = Path(telephony.__file__).resolve().parents[1] / "sim"
    for path in package.glob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                assert node.func.attr not in ("place_call", "create_sip_participant"), path.name


# --------------------------------------------------------------------------- #
#  Headless calls
# --------------------------------------------------------------------------- #


async def headless(outcome, brain, steps, **plan_overrides):
    await init_db()
    plan = make_plan(**plan_overrides)

    async def main():
        with fake_telephony(default=outcome) as fake:
            return await run_headless_call(plan, brain, ScriptedCaller(steps), fake=fake)

    result = await in_virtual_time(main)
    async with session_scope() as session:
        row = await session.get(Call, plan.call_id)
        audits = (
            await session.execute(select(ComplianceAudit).where(ComplianceAudit.call_id == plan.call_id))
        ).scalars().all()
    assert [a.verdict for a in audits] == ["allow"]
    return plan, result, row


async def test_a_full_headless_call_from_gate_to_stored_record():
    plan, result, row = await headless(
        Outcome.ANSWERED,
        ScriptedAgent(
            ["Thursday at four is free."],
            analysis={"summary": "Offered Thursday.", "outcome": "goal_achieved"},
        ),
        ["Kal appointment mil sakta hai kya?", HangUp()],
        first_message="Namaste, this is an AI assistant from City Clinic.",
        metadata={"brief_id": "b1"},
    )
    assert result.journal.state is AttemptState.ANSWERED
    assert result.journal.steps == FULL_DIAL
    # Six seconds of ringing happen before the conversation starts.
    ring = result.conversation.events[0].timestamp - result.journal.sip_requested_at.timestamp()
    assert ring == pytest.approx(6.0, abs=0.1)

    assert row.status == "completed" and row.outcome == "goal_achieved"
    assert row.summary == "Offered Thursday." and row.cost_total > 0
    assert [(line["speaker"], line["text"].strip()) for line in row.transcript] == [
        ("agent", "Namaste, this is an AI assistant from City Clinic."),
        ("user", "Kal appointment mil sakta hai kya?"),
        ("agent", "Thursday at four is free."),
    ]


async def test_headless_unanswered_call_is_recorded_without_a_conversation():
    _, result, row = await headless(Outcome.BUSY, ScriptedAgent(), [])
    assert result.conversation is None
    assert (row.status, row.transcript) == ("busy", [])


async def test_headless_voicemail():
    _, result, row = await headless(Outcome.VOICEMAIL, ScriptedAgent(), parse_steps(PERSONAS["voicemail"]))
    assert "leave a message" in row.transcript[1]["text"]
    assert result.conversation.ended_by == "agent"


# --------------------------------------------------------------------------- #
#  Real-LLM mode
# --------------------------------------------------------------------------- #


async def test_live_llm_is_off_by_default_and_budgeted(monkeypatch):
    from control_plane.sim.live import LiveAgent, LiveBudget, LiveBudgetSpent, LiveLLMDisabled, LivePersona
    from core.providers.base import Message, ToolCall

    monkeypatch.delenv("SIM_LIVE_LLM", raising=False)
    with pytest.raises(LiveLLMDisabled):
        LiveBudget()
    monkeypatch.setenv("SIM_LIVE_LLM", "1")
    assert LiveBudget().limit_usd == 2.0

    requests = []

    class StubLLM:
        async def generate(self, messages, **kwargs):
            requests.append(messages)
            return SimpleNamespace(text="HANGUP" if len(requests) > 2 else "Haan?", tool_calls=(), cost_usd=0.5)

    budget = LiveBudget(1.5)
    persona = LivePersona(StubLLM(), budget, character="impatient")
    assert await persona.next_line([("agent", "Hello."), ("user", "Yes?")]) == "Haan?"
    assert [m["role"] for m in requests[0]] == ["system", "user", "assistant"]

    history = [
        Message("assistant", "", tool_calls=[ToolCall("t1", "fee", {"a": 1})]),
        Message("tool", "500", tool_call_id="t1"),
    ]
    assert (await LiveAgent(StubLLM(), budget).reply(history, None)).text == "Haan?"
    assert requests[1][0]["tool_calls"][0]["function"] == {"name": "fee", "arguments": '{"a": 1}'}
    assert requests[1][1]["tool_call_id"] == "t1"

    assert await persona.next_line([]) is None
    with pytest.raises(LiveBudgetSpent):
        await persona.next_line([])
