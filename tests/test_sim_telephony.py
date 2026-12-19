"""FakeTelephony behind the frozen ``place_call``: journal order, outcomes, crash points."""

from __future__ import annotations

import ast
import asyncio
import itertools
import os
import uuid
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest  # noqa: E402
from sqlalchemy import select  # noqa: E402

from control_plane.compliance.gate import can_dial  # noqa: E402
from control_plane.compliance.permit import (  # noqa: E402
    PERMIT_TTL_S,
    AttemptJournal,
    PermitInvalid,
    issue_permit,
)
from control_plane.db.models import DEFAULT_WORKSPACE_ID, Agent, Call, ComplianceAudit  # noqa: E402
from control_plane.db.session import init_db  # noqa: E402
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
from core.engine.events import EventType  # noqa: E402
from core.sim import (  # noqa: E402
    PERSONAS,
    HangUp,
    Interrupt,
    LoopClock,
    ScriptedAgent,
    ScriptedCaller,
    in_virtual_time,
    parse_steps,
    run_virtual,
    sim_agent_config,
)
from core.sim.vtime import DEFAULT_START  # noqa: E402
from core.utils.clock import FakeClock  # noqa: E402
from tests.db import system_session  # noqa: E402

#: These tests are about what happens once a call may be made.
pytestmark = pytest.mark.usefixtures("gate_open")

PHONE = "+919800000001"
_numbers = itertools.count(919820000001)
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
        (Outcome.REJECTED, AttemptState.ENDED, "declined", 603),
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


async def test_a_permit_for_another_attempt_is_not_consumed():
    clock = FakeClock()
    plan, permit, _ = attempt(clock)
    journal = MemoryJournal("attempt-2", permit.nonce, clock=clock)
    assert not await journal.consume_permit(permit)
    assert journal.state is AttemptState.CLAIMED


@pytest.mark.parametrize("report,state", [("answered", AttemptState.ANSWERED), ("no_answer", AttemptState.ENDED)])
async def test_whichever_report_comes_first_wins(report, state):
    clock = FakeClock()
    plan, permit, journal = attempt(clock)
    dialer_records = journal.record_sip_outcome

    async def worker_was_faster(**outcome):
        journal.worker_report(report)
        await dialer_records(**outcome)

    journal.record_sip_outcome = worker_was_faster
    with fake_telephony(clock=clock, default=Outcome.BUSY):
        await place_call(permit, plan, journal, clock=clock)
    assert (journal.state, journal.call_status) == (state, report)

    with pytest.raises(JournalViolation, match="twice"):  # the worker excuses one late report
        await dialer_records(answered=False, sip_call_id=None, call_status="busy", sip_status_code=486)

    # And the other way round: the dialer was first.
    plan, permit, journal = attempt(clock)
    with fake_telephony(clock=clock):
        await place_call(permit, plan, journal, clock=clock)
    with pytest.raises(JournalViolation, match="twice"):
        await journal.record_sip_outcome(
            answered=True, sip_call_id=None, call_status="answered", sip_status_code=200
        )
    journal.worker_report("answered")
    assert (journal.state, journal.sip_status_code) == (AttemptState.ANSWERED, 200)
    journal.worker_report("completed")
    journal.worker_report("answered")
    assert (journal.state, journal.call_status) == (AttemptState.ENDED, "answered")


def test_cancelling_while_the_phone_rings_ends_the_call_unanswered():
    async def main():
        clock = LoopClock()
        answered = []

        async def worker(room):
            await room.answered.wait()
            answered.append(room)

        with fake_telephony(worker=worker, default=Dial(ring_s=20)) as fake:
            plan, permit, journal = attempt(clock)
            dial = asyncio.create_task(place_call(permit, plan, journal, clock=clock))
            await asyncio.sleep(5)
            journal.cancel()
            await dial
            return clock.monotonic() - 1_000, journal, answered, fake.rooms

    elapsed, journal, answered, rooms = run_virtual(main)
    assert elapsed <= 6 and answered == [] and rooms == {}
    assert (journal.state, journal.call_status) == (AttemptState.ENDED, "no_answer")
    assert journal.steps == FULL_DIAL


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


async def headless(dial, brain, steps, call_kwargs=None, *, verdict="allow", on_session=None, **plan_overrides):
    await init_db()
    plan = make_plan(**{"phone": f"+{next(_numbers)}", **plan_overrides})
    if call_kwargs is None:
        async with system_session() as session:
            agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name="Sim", config={})
            session.add(agent)
        call_kwargs = {"agent_id": agent.id, "disclose_ai": True, "on_session": on_session}

    async def main():
        with fake_telephony(default=dial) as fake:
            return await run_headless_call(plan, brain, ScriptedCaller(steps), fake=fake, **call_kwargs)

    result = await in_virtual_time(main)
    async with system_session() as session:
        row = await session.get(Call, plan.call_id)
        audits = (
            await session.execute(select(ComplianceAudit).where(ComplianceAudit.call_id == plan.call_id))
        ).scalars().all()
    assert [a.verdict for a in audits] == [verdict]
    return plan, result, row


async def test_a_full_headless_call_from_gate_to_stored_record():
    plan, result, row = await headless(
        Dial(),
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
    assert result.conversation.while_ringing == []
    # Every stored time is on the simulated clock.
    assert row.started_at == DEFAULT_START
    assert (row.answered_at - row.started_at).total_seconds() == pytest.approx(6, abs=0.01)
    assert row.started_at + timedelta(seconds=row.duration_s) == pytest.approx(
        row.ended_at, abs=timedelta(seconds=1)
    )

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
    assert row.answered_at is None and row.duration_s == pytest.approx(6, abs=0.01)


async def test_nothing_is_said_while_the_phone_rings():
    """The session exists from dispatch, as in ``worker/agent.py``; the phone rings for 25 s."""
    _, result, _ = await headless(Dial(ring_s=25), ScriptedAgent(), ["Haan ji?", HangUp()])
    assert result.conversation is not None
    assert [str(e.type) for e in result.conversation.while_ringing] == []
    assert result.conversation.lines("agent")[0] == "Hello, this is the Voxa assistant."


@pytest.mark.parametrize("outcome", [Outcome.BUSY, Outcome.ANSWERED])
async def test_a_worker_that_breaks_while_the_phone_rings_fails_the_test(outcome):
    def broken(_session, _line):
        raise LookupError("broken worker")

    with pytest.raises(LookupError, match="broken worker"):
        await headless(outcome, ScriptedAgent(), [], on_session=broken)


async def test_the_sim_worker_honours_the_plan_like_the_real_one():
    disclosure = "This is an AI assistant calling for Asha, and this call is recorded for her."
    _, result, _ = await headless(
        Dial(),
        ScriptedAgent(),
        [Interrupt("Wait, stop talking.", after_s=1.0), HangUp()],
        first_message=disclosure,
        extra_context="# This call (authoritative)",
    )
    session = result.conversation.session
    assert result.conversation.lines("agent")[0] == disclosure
    assert not result.conversation.of_type(EventType.USER_INTERRUPTED_AGENT)
    assert "# This call (authoritative)" in session.context.system_prompt
    assert session.metadata["timezone"]


async def test_the_gate_is_told_the_truth_about_the_call(monkeypatch):
    from control_plane.db.models import CallBrief, Contact
    from control_plane.sim import headless as module

    await init_db()
    async with system_session() as session:
        agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name="Sim", config={})
        contact = Contact(workspace_id=DEFAULT_WORKSPACE_ID, phone_number="+919800000077")
        session.add_all([agent, contact])
        await session.flush()
        brief = CallBrief(
            workspace_id=DEFAULT_WORKSPACE_ID, kind="reminder", target_phone=PHONE, agent_id=agent.id,
            contact_id=contact.id, self_demo=True, spec={"constraints": {"disclose_ai": False}},
        )
        session.add(brief)
        await session.flush()
        ids = (agent.id, contact.id, brief.id)

    requests = []

    async def spy(session, request):
        requests.append(request)
        return await can_dial(session, request)

    monkeypatch.setattr(module, "can_dial", spy)
    _, _, row = await headless(Outcome.BUSY, ScriptedAgent(), [], {}, verdict="block", brief_id=ids[2])
    await headless(Outcome.BUSY, ScriptedAgent(), [], {}, verdict="block")
    await headless(Outcome.BUSY, ScriptedAgent(), [], {"agent_id": ids[0], "disclose_ai": True})
    seen = [(r.agent_id, r.contact_id, r.self_demo, r.disclose_ai) for r in requests]
    assert seen == [(ids[0], ids[1], True, False), (None, None, False, False), (ids[0], None, False, True)]
    assert (row.agent_id, row.contact_id, row.brief_id) == ids


async def test_headless_refuses_a_backend_that_is_not_registered():
    stray = FakeTelephony()
    with fake_telephony(), pytest.raises(FakeTelephonyForbidden, match="registered"):
        await run_headless_call(make_plan(), ScriptedAgent(), ScriptedCaller([]), fake=stray)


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
