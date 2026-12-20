"""Wake-up and reminder calls: ringing again, snoozing, finishing (ARCHITECTURE §11.1 P5)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import httpx
import pytest
from sqlalchemy import select

from control_plane.briefs import analysis, lifecycle
from control_plane.db.models import Agent, Call, CallBrief, Event, Task
from control_plane.db.session import session_scope
from control_plane.events.types import EventType
from control_plane.jobs import ClaimedJob
from control_plane.main import app
from control_plane.notify.notices import notice_for
from control_plane.personal import reminders, tasks
from control_plane.personal.schemas import TaskCreate
from control_plane.personal.voice_feature import FEATURE
from control_plane.scheduler import dialer
from control_plane.scheduler.dialer import Dialer
from control_plane.security.calltoken import mint_call_token
from control_plane.sim import Outcome, fake_telephony
from control_plane.sim.headless import sim_worker
from core.nlp.awake import answered
from core.sim import HangUp, LoopClock, Rule, ScriptedAgent, ScriptedCaller, in_virtual_time, sim_agent_config
from core.sim.vtime import DEFAULT_START, real_io
from core.utils.clock import FakeClock
from tests.calls import park_other_dials
from tests.connector_kit import SERVICE, http_client, new_call, scoped
from tests.db import system_session
from tests.test_scheduler import attempts_of, brief_of, report, status_of
from tests.test_voxa_personal import open_line, ready_person  # noqa: F401
from worker.bridge import ControlPlaneClient
from worker.reminders import handlers

SEVEN = datetime(2027, 3, 1, 1, 30, tzinfo=UTC)  # seven in the morning in India
ASLEEP = [{"speaker": "agent", "text": "Are you awake?"}, {"speaker": "user", "text": "hmm"}]
AWAKE = [{"speaker": "agent", "text": "Are you awake?"}, {"speaker": "user", "text": "haan, uth gaya"}]


@pytest.fixture(autouse=True)
def _line(open_line):  # noqa: F811
    """Every call here goes through the real gate."""


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(SEVEN - timedelta(hours=1))


async def new_reminder(person, clock, *, at=SEVEN, kind="wakeup", text="", **fields) -> str:
    await park_other_dials()
    with scoped(person):
        async with session_scope() as session:
            wanted = reminders.ReminderCreate(kind=kind, text=text, run_at=at, **fields)
            return (await reminders.create(session, wanted, user_id=person.user_id, clock=clock)).id


async def upcoming(person, clock) -> list[reminders.ReminderOut]:
    with scoped(person):
        async with session_scope() as session:
            return await reminders.upcoming(session, user_id=person.user_id, clock=clock)


async def past(person) -> list[reminders.ReminderOut]:
    with scoped(person):
        async with session_scope() as session:
            return await reminders.past(session, user_id=person.user_id)


async def notices(person) -> list[str]:
    async with system_session() as session:
        rows = await session.execute(
            select(Event).where(Event.workspace_id == person.workspace_id).order_by(Event.id)
        )
        return [n.title for event in rows.scalars() if (n := notice_for(event))]


async def ring(clock) -> int:
    with fake_telephony(clock=clock) as fake:
        await Dialer(clock=clock).drain()
        return len(fake.sip_requests)


# -- trying again ---------------------------------------------------------------


async def test_a_wake_up_rings_every_few_minutes_until_the_tries_are_used(clock):
    person = await ready_person()
    brief_id = await new_reminder(person, clock)
    clock.advance(3600)
    rang = []
    with fake_telephony(clock=clock, default=Outcome.NO_ANSWER) as fake:
        for _ in range(20):
            before = len(fake.sip_requests)
            await Dialer(clock=clock).drain()
            if len(fake.sip_requests) > before:
                rang.append((clock.now() - SEVEN).total_seconds() / 60)
                if (await status_of(brief_id))[0] == "dialing":
                    await report(brief_id, clock, status="no_answer")
            clock.advance(60)
    assert len(rang) == 4 and rang[0] < 1
    assert all(3 <= b - a <= 5 for a, b in zip(rang, rang[1:]))
    assert rang[-1] < 15  # never late
    assert await status_of(brief_id) == ("failed", "MAX_ATTEMPTS")
    assert await notices(person) == ["You missed your wake-up call"]


async def test_picking_up_is_not_being_awake(clock):
    person = await ready_person()
    brief_id = await new_reminder(person, clock)
    clock.advance(3600)
    for tries in range(1, 4):
        assert await ring(clock) == 1
        await report(brief_id, clock, transcript=ASLEEP, answered_at=clock.now())
        brief = await brief_of(brief_id)
        assert (brief.status, brief.attempts_made) == ("scheduled", tries)
        assert brief.next_attempt_at - clock.now() == timedelta(minutes=3)
        clock.advance(181)
    await ring(clock)
    await report(brief_id, clock, transcript=ASLEEP, answered_at=clock.now())
    assert await status_of(brief_id) == ("done", "NOT_AWAKE")
    assert await notices(person) == ["You may have slept through your wake-up call"]
    assert [r.status for r in await past(person)] == ["failed"]


async def test_an_answer_ends_the_tries(clock):
    person = await ready_person()
    brief_id = await new_reminder(person, clock)
    clock.advance(3600)
    await ring(clock)
    await report(brief_id, clock, transcript=AWAKE, answered_at=clock.now(), summary="Up.")
    assert await status_of(brief_id) == ("done", None)
    clock.advance(600)
    assert await ring(clock) == 0 and await notices(person) == []


async def test_a_voicemail_is_not_awake(clock):
    person = await ready_person()
    brief_id = await new_reminder(person, clock)
    clock.advance(3600)
    await ring(clock)
    machine = [*ASLEEP, {"speaker": "user", "text": "Please leave a message after the tone"}]
    values = {"transcript": machine, "answered_at": clock.now(), "outcome": "voicemail", "summary": "x"}
    await report(brief_id, clock, **values)
    assert (await status_of(brief_id))[0] == "scheduled"


@pytest.mark.parametrize("heard", [ASLEEP, AWAKE])
async def test_a_wake_up_that_gives_up_late_tells_the_owner(clock, heard):
    """The report comes after the grace: no more rings, and not a quiet "done"."""
    person = await ready_person()
    brief_id = await new_reminder(person, clock)
    clock.advance(3600)
    await ring(clock)
    picked_up = clock.now()
    clock.advance(20 * 60)
    machine = {"outcome": "voicemail", "summary": "x"} if heard is AWAKE else {}
    await report(brief_id, clock, transcript=heard, answered_at=picked_up, **machine)
    assert await status_of(brief_id) == ("done", "NOT_AWAKE")
    assert await notices(person) == ["You may have slept through your wake-up call"]
    assert await ring(clock) == 0


async def test_a_voice_that_could_not_be_judged_is_not_awake(clock):
    """It may have been a machine: the owner hears of it, and nobody is rung again."""
    person = await ready_person()
    brief_id = await new_reminder(person, clock)
    clock.advance(3600)
    await ring(clock)
    await report(brief_id, clock, transcript=AWAKE, answered_at=clock.now())
    assert await status_of(brief_id) == ("in_progress", None)
    _, call = (await attempts_of(brief_id))[-1]
    with scoped(person):
        await analysis.give_up(call.id, call.analysis_rev)
    assert await status_of(brief_id) == ("done", "NOT_AWAKE")
    assert await notices(person) == ["You may have slept through your wake-up call"]


@pytest.mark.parametrize("late", [0, 8])
async def test_the_grace_counts_from_the_planned_time(clock, late):
    """However the tries are spaced, none rings more than 15 minutes after it."""
    person = await ready_person()
    brief_id = await new_reminder(person, clock)
    async with system_session() as session:
        brief = await session.get(CallBrief, brief_id)
        retries = {"max": 9, "backoff_s": [240], "only_if": ["no_answer"]}
        brief.spec = {**brief.spec, "schedule": {**brief.spec["schedule"], "retries": retries}}
        brief.retry_max = 9
    clock.advance(3600 + late * 60)
    rang = []
    with fake_telephony(clock=clock, default=Outcome.NO_ANSWER) as fake:
        for _ in range(40):
            before, at = len(fake.sip_requests), clock.now()
            await Dialer(clock=clock).drain()
            if len(fake.sip_requests) > before:
                rang.append((at - SEVEN).total_seconds() / 60)
            if (await status_of(brief_id))[0] == "dialing":
                await report(brief_id, clock, status="no_answer")
            clock.advance(60)
    assert len(rang) >= 2 and max(rang) <= 15, rang
    assert (await status_of(brief_id))[0] == "failed"
    assert await notices(person) == ["You missed your wake-up call"]


async def test_a_wake_up_never_rings_after_its_grace(clock):
    person = await ready_person()
    brief_id = await new_reminder(person, clock)
    clock.advance(3600 + 16 * 60)
    assert await ring(clock) == 0
    assert await status_of(brief_id) == ("failed", "MISSED")
    assert await notices(person) == ["Your wake-up call did not happen"]


@pytest.mark.parametrize("late,told", [(1, []), (6, ["Your wake-up call was late"])])
async def test_the_owner_hears_once_that_it_was_late(clock, late, told):
    person = await ready_person()
    brief_id = await new_reminder(person, clock)
    clock.advance(3600 + late * 60)
    assert await ring(clock) == 1
    async with system_session() as session:
        query = select(Event).where(Event.subject_id == brief_id, Event.type == EventType.BRIEF_DIALING.value)
        event = (await session.execute(query)).scalar_one()
    (consumer,) = FEATURE.consumers
    for wanted in consumer(event):
        job = ClaimedJob(1, wanted.kind, wanted.payload, person.workspace_id, 1, 5, "test")
        with scoped(person):
            for _ in range(2):
                await FEATURE.jobs[wanted.kind](job)
    assert await notices(person) == told


@pytest.mark.parametrize("lines,awake", [
    ([], False),
    ([("user", "haan? hello?"), ("agent", "Are you awake?")], False),  # into the ringing phone
    ([("agent", "x"), ("user", "Hello"), ("user", "hmm...")], False),
    ([("agent", "x"), ("user", "हम्म"), ("user", "हेलो?")], False),
    ([("agent", "x"), ("user", "हाँ")], True),
    ([("agent", "x"), ("user", "yes")], True),
    ([("agent", "x"), ("user", "hello"), ("agent", "y"), ("user", "Band karo")], True),
    ([("user", "I am up")], True),  # no agent line was stored
])
def test_a_murmur_is_not_an_answer(lines, awake):
    assert answered(lines) is awake


# -- snooze and done --------------------------------------------------------------


async def live(brief_id) -> tuple[str, dict[str, str]]:
    """The brief's call, and headers with a token for it."""
    token, token_hash = mint_call_token()
    _, call = (await attempts_of(brief_id))[-1]
    async with system_session() as session:
        (await session.get(Call, call.id)).call_token_hash = token_hash
    return call.id, {**SERVICE, "X-Call-Token": token}


async def ask(call, path, body=None) -> dict:
    async with http_client() as client:
        answer = await client.post(f"/internal/v1/calls/{call[0]}/{path}", json=body or {}, headers=call[1])
    assert answer.status_code == 200, answer.text
    return answer.json()


@pytest.mark.parametrize("minutes,heard,expected", [
    (20, ["5 minute aur"], 5), (45, ["later please"], 5), (20, ["call me in twenty minutes"], 20),
    (20, ["I get up at nine"], None),
])
async def test_it_is_put_off_by_what_they_said_not_by_what_the_model_wrote(clock, minutes, heard, expected):
    person = await ready_person()
    brief_id = await new_reminder(person, clock)
    clock.advance(3600)
    await ring(clock)
    answer = await ask(await live(brief_id), "snooze", {"minutes": minutes, "heard": heard})
    if expected is None:
        assert answer["status"] == "refused" and "how many minutes" in answer["content"]
        return
    assert answer["status"] == "ok", answer
    async with system_session() as session:
        query = select(CallBrief.run_at).where(CallBrief.parent_brief_id == brief_id)
        away = (await session.execute(query)).scalar_one() - datetime.now(UTC)
    assert timedelta(minutes=expected - 1) < away <= timedelta(minutes=expected)


async def test_a_wake_up_can_be_put_off_three_times(clock):
    person = await ready_person()
    brief_id = first = await new_reminder(person, clock)
    clock.advance(3600)
    for n in range(1, 4):
        await ring(clock)
        call = await live(brief_id)
        # The second request in one call changes the time and makes no second call.
        assert (await ask(call, "snooze", {"minutes": 20}))["status"] == "ok"
        assert (await ask(call, "snooze"))["status"] == "ok"
        await report(brief_id, clock, transcript=ASLEEP, answered_at=clock.now())
        assert await status_of(brief_id) == ("done", None)  # it does not ring twice
        (again,) = await upcoming(person, clock)
        brief = await brief_of(again.id)
        assert (brief.idempotency_key, brief.retry_max) == (f"snooze:{first}:{n}", 3)
        assert timedelta(minutes=4) < brief.run_at - datetime.now(UTC) <= timedelta(minutes=5)
        brief_id = again.id
        clock = FakeClock(brief.run_at + timedelta(seconds=1))
    await ring(clock)
    refused = await ask(await live(brief_id), "snooze")
    assert refused["status"] == "refused" and "3 times" in refused["content"]


async def test_done_finishes_the_task(clock):
    person = await ready_person()
    with scoped(person):
        async with session_scope() as session:
            task = await tasks.add(
                session, TaskCreate(title="Pay rent"), user_id=person.user_id, source="dashboard"
            )
    brief_id = await new_reminder(person, clock, kind="reminder", text="Pay rent", task_id=task.id)
    clock.advance(3600)
    await ring(clock)
    call = await live(brief_id)
    await ask(call, "snooze", {"minutes": 10})
    await report(brief_id, clock, transcript=AWAKE, answered_at=clock.now())
    for path in ("reminder-done", "snooze"):
        assert (await ask(call, path))["status"] == "refused"  # the call is over

    (again,) = await upcoming(person, clock)
    clock = FakeClock(again.run_at + timedelta(seconds=1))
    await ring(clock)
    call = await live(again.id)
    for _ in range(2):
        assert (await ask(call, "reminder-done"))["status"] == "ok"
    await report(again.id, clock, transcript=AWAKE, answered_at=clock.now())
    async with system_session() as session:
        assert (await session.get(Task, task.id)).status == "done"
    assert {r.id: r.answer for r in await past(person)} == {brief_id: "snoozed", again.id: "done"}


async def test_who_gets_up_after_all_is_not_called_again(clock):
    person = await ready_person()
    brief_id = await new_reminder(person, clock)
    clock.advance(3600)
    await ring(clock)
    call = await live(brief_id)
    await ask(call, "snooze")
    assert (await ask(call, "reminder-done"))["status"] == "ok"
    await report(brief_id, clock, transcript=AWAKE, answered_at=clock.now())
    assert await upcoming(person, clock) == []


@pytest.mark.parametrize("said", ["reminder-done", "snooze"])
@pytest.mark.parametrize("answered_", [True, False])
async def test_a_worker_that_dies_after_the_answer_does_not_ring_again(clock, said, answered_):
    person = await ready_person()
    brief_id = await new_reminder(person, clock)
    clock.advance(3600)
    await ring(clock)
    await ask(await live(brief_id), said)
    times = {"answered_at": clock.now()} if answered_ else {"ended_reason": "unknown_outcome"}
    status = "completed" if answered_ else "failed"
    await report(brief_id, clock, status=status, transcript=[], source="reconciled", **times)
    assert await status_of(brief_id) == ("done", None)
    assert len(await upcoming(person, clock)) == (said == "snooze")  # the snoozed call only
    assert await notices(person) == []


async def test_only_the_calls_own_worker_may_snooze_and_only_a_reminder():
    person = await ready_person()
    call_id, headers = await new_call(person)
    assert (await ask((call_id, headers), "snooze"))["status"] == "refused"
    _, foreign = await new_call(await ready_person())
    async with http_client() as client:
        for wrong in (SERVICE, {**SERVICE, "X-Call-Token": "wrong"}, foreign):
            for path in ("snooze", "reminder-done"):
                answer = await client.post(f"/internal/v1/calls/{call_id}/{path}", json={}, headers=wrong)
                assert answer.status_code in (401, 403, 404), answer.text
        for minutes in (0, 61, -5):
            answer = await client.post(
                f"/internal/v1/calls/{call_id}/snooze", json={"minutes": minutes}, headers=headers
            )
            assert answer.status_code == 422


# -- the whole call ---------------------------------------------------------------


async def talk(person, brief_id, brain, caller):
    """Claim, gate, plan, dial, engine, worker tools and report. Only the phone and the models are fake."""
    async with system_session() as session:
        query = select(Agent).where(Agent.workspace_id == person.workspace_id)
        for agent in (await session.execute(query)).scalars():
            agent.config = sim_agent_config(first_message="How can I help?").model_dump(mode="json")

    def outside_virtual_time(handler):
        async def run(arguments, context):
            with real_io():
                return await handler(arguments, context)

        return run

    async def whole_call():
        clock = LoopClock()
        with real_io():
            claimed = await dialer.claim_brief(brief_id, clock=clock)
        assert claimed.status == "dialing", claimed
        plan = claimed.plan
        client = ControlPlaneClient(
            "http://test", SERVICE["X-Service-Token"], transport=httpx.ASGITransport(app=app)
        )
        sessions: list = []
        ours = handlers(client, plan, plan.call_token, lambda: sessions[0].context.transcript)
        ours = {name: outside_virtual_time(handler) for name, handler in ours.items()}
        fake.worker = sim_worker(brain, caller, tools=ours, on_session=lambda session, _line: sessions.append(session))
        await dialer._dial(claimed, owner=dialer.OWNER, clock=clock)
        result = await fake.room_for(claimed.call_id).worker
        with real_io():
            async with session_scope() as session:
                await lifecycle.finalise(
                    session, claimed.call_id, **result.payload, answered_at=clock.now(), now=clock.now()
                )
        return plan, result

    with fake_telephony() as fake, scoped(person):
        return await in_virtual_time(whole_call)


async def test_five_more_minutes_said_in_a_simulated_wake_up_call():
    """P-3."""
    person = await ready_person()
    brief_id = await new_reminder(person, FakeClock(DEFAULT_START - timedelta(hours=1)), at=DEFAULT_START)
    brain = ScriptedAgent(
        rules=[Rule("5 minute", tools=[("snooze", {"minutes": 5})], then="Theek hai, phir call karungi.")]
    )
    plan, result = await talk(person, brief_id, brain, ScriptedCaller(["bas 5 minute aur", HangUp()]))

    assert any(line in result.lines("agent")[0] for line in ("नींद खुल गई", "Are you awake?"))
    assert result.tools == ["snooze"]
    offered = {t["name"] for t in plan.agent_config["tools"]}
    assert {"snooze", "reminder_done", "end_call"} <= offered and "more sleep" in plan.extra_context
    assert (await status_of(brief_id))[0] == "done"
    async with system_session() as session:
        query = select(CallBrief).where(CallBrief.parent_brief_id == brief_id)
        again = (await session.execute(query)).scalar_one()
    assert again.status == "scheduled" and again.requested_purpose == "personal_self"
    assert again.target_phone == (await brief_of(brief_id)).target_phone


async def test_a_simulated_reminder_is_said_first_and_marked_done():
    person = await ready_person()
    early = FakeClock(DEFAULT_START - timedelta(hours=1))
    brief_id = await new_reminder(person, early, at=DEFAULT_START, kind="reminder", text="Maa ko phone karna hai")
    brain = ScriptedAgent(rules=[Rule("ho gaya", tools=[("reminder_done", {})], then="Badhiya!")])
    _, result = await talk(person, brief_id, brain, ScriptedCaller(["haan, ho gaya", HangUp()]))
    assert "Maa ko phone karna hai" in result.lines("agent")[0]
    assert result.tools == ["reminder_done"]
    (reminder,) = await past(person)
    assert (reminder.status, reminder.answer) == ("done", "done")


async def test_a_worker_that_cannot_set_the_next_call_says_so():
    """Somebody who believes in a call that never comes oversleeps."""
    from types import SimpleNamespace

    down = httpx.MockTransport(lambda request: httpx.Response(503))
    client = ControlPlaneClient("http://test", "x", transport=down)
    ours = handlers(client, SimpleNamespace(kind="wakeup", call_id="c"), "t")
    assert "set an alarm themselves" in await ours["snooze"]({"minutes": 5}, None)
    assert handlers(client, SimpleNamespace(kind="followup", call_id="c"), "t") == {}
