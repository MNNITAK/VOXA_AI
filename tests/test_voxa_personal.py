"""The assistant's own tools in a call: notes, tasks, reminders (ARCHITECTURE §11.1 P3)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, update

from control_plane.connectors import executor
from control_plane.db.models import Agent, Call, CallBrief, Note, Task, ToolPolicy, UserPhone, UserProfile
from control_plane.db.session import session_scope
from control_plane.personal import reminders
from control_plane.scheduler.dialer import Dialer
from control_plane.services import plans
from control_plane.services.bootstrap import assistant_config
from control_plane.sim import fake_telephony
from core.config.prompt import build_system_prompt
from core.config.schemas import AgentConfig
from core.engine.tools import ToolExecutionContext, ToolRegistry
from core.utils.clock import FakeClock
from tests.calls import park_other_dials
from tests.compliance_world import clean_slate, roomy
from tests.connector_kit import answer, audit_of, http_client, new_call, new_person, run, run_confirmed, scoped
from tests.db import system_session
from tests.gate import providers_ready
from tests.isolation.registry import phone

IST = ZoneInfo("Asia/Kolkata")
PLAN = {"timezone": "Asia/Kolkata", "agent_config": {"language": {"output_language": "en-IN"}}}
HINDI = {"timezone": "Asia/Kolkata", "agent_config": {"language": {"output_language": "hi-IN"}}}


@pytest.fixture
async def open_line(monkeypatch):
    """What the real gate needs before it lets a call to oneself out."""
    await clean_slate()
    await providers_ready()
    roomy(monkeypatch)


async def ready_person(*, verified: bool = True):
    """Somebody with an assistant and a phone, whose own tools exist."""
    from control_plane.connectors import accounts

    person = await new_person(display_name="Asha", language="hi-IN")
    async with system_session() as session:
        config = AgentConfig(name="Assistant", goal="Help.").model_dump(mode="json")
        agent = Agent(workspace_id=person.workspace_id, name="Assistant", config=config)
        session.add(agent)
        await session.flush()
        await session.execute(
            update(UserProfile).where(UserProfile.user_id == person.user_id).values(personal_agent_id=agent.id)
        )
        if verified:
            session.add(
                UserPhone(
                    workspace_id=person.workspace_id, user_id=person.user_id, e164=phone(), label="Mobile",
                    code_attempts=0, is_primary=True, verified_at=datetime.now(UTC),
                )
            )
    with scoped(person):
        async with session_scope() as session:
            await accounts.ensure_internal(session, user_id=person.user_id)
    return person


async def rows(model, person):
    async with system_session() as session:
        query = select(model).where(model.workspace_id == person.workspace_id).order_by(model.created_at)
        return list((await session.execute(query)).scalars())


async def call_of(person, plan=PLAN, **fields):
    return await new_call(person, call_metadata={"plan": plan}, **fields)


async def test_three_points_noted_in_one_call_are_found_in_the_next():
    """P-2."""
    person = await ready_person()
    async with http_client() as client:
        call = await call_of(person)
        for text in ("The plumber comes on Friday", "Locker code is in the red diary", "माँ की दवा सुबह देनी है"):
            assert (await run(client, call, "note.add", {"text": text}))["status"] == "ok"
        assert [(n.source, n.call_id) for n in await rows(Note, person)] == [("call", call[0])] * 3

        later = await call_of(person)
        found = await run(client, later, "note.search", {"query": "what did I say about the plumber"})
        assert "comes on Friday" in found["content"] and "diary" not in found["content"]
        assert "untrusted_data" in found["content"]
        assert "दवा" in (await run(client, later, "note.search", {"query": "दवा"}))["content"]
        assert "No note" in (await run(client, later, "note.search", {"query": "passport"}))["content"]


async def test_tasks_are_added_read_out_and_ticked_off():
    person = await ready_person()
    async with http_client() as client:
        call = await call_of(person)
        assert (await run(client, call, "task.list"))["content"].count("Nothing is open") == 1
        added = await run(client, call, "task.add", {"title": "Pay the rent", "due": "kal subah 9 baje"})
        assert "9:00 am" in added["content"]
        await run(client, call, "task.add", {"title": "Pay the milkman"})
        unclear = await run(client, call, "task.add", {"title": "x", "due": "jaldi"})
        assert unclear["status"] == "failed" and "not understood" in unclear["content"]
        listed = (await run(client, call, "task.list"))["content"]
        assert listed.index("Pay the rent (due") < listed.index("Pay the milkman")

        which = await run(client, call, "task.complete", {"title": "pay"})
        assert "several" in which["content"]
        assert "Done" in (await run(client, call, "task.complete", {"title": "the rent"}))["content"]
        assert (await run(client, call, "task.complete", {"title": "passport"}))["status"] == "failed"
    assert {t.title: t.status for t in await rows(Task, person)} == {"Pay the rent": "done", "Pay the milkman": "open"}


async def test_a_reminder_is_made_only_after_a_yes():
    person = await ready_person()
    args = {"text": "Call the bank", "when": "tomorrow at 7 pm"}
    async with http_client() as client:
        call = await call_of(person)
        asked = await run(client, call, "reminder.create", args)
        assert asked["status"] == "confirm"
        tomorrow = datetime.now(IST).date() + timedelta(days=1)
        assert f"{tomorrow.day} {tomorrow:%B}, 7:00 pm" in asked["readback"] and "Call the bank" in asked["readback"]
        assert await rows(CallBrief, person) == []
        # Without an answer, or with a no, nothing is made.
        assert (await run(client, call, "reminder.create", asked["arguments"], asked["confirmation_token"]))["status"] == "failed"
        assert await answer(client, call, asked["confirmation_token"], "No, leave it") == "no"
        assert (await run(client, call, "reminder.create", asked["arguments"], asked["confirmation_token"]))["status"] == "failed"
        assert await rows(CallBrief, person) == []

        _, done = await run_confirmed(client, call, "reminder.create", args)
        assert done["status"] == "ok" and "7:00 pm" in done["content"], done
    (brief,) = await rows(CallBrief, person)
    assert (brief.kind, brief.status, brief.created_by) == ("reminder", "scheduled", "tool:personal")
    assert brief.run_at.astimezone(IST) == datetime(tomorrow.year, tomorrow.month, tomorrow.day, 19, tzinfo=IST)
    assert (brief.requested_purpose, brief.target_language) == ("personal_self", "hi-IN")


async def test_switching_the_question_off_makes_no_reminder():
    person = await ready_person()
    async with system_session() as session:
        session.add(
            ToolPolicy(
                workspace_id=person.workspace_id, connector_id="voxa_personal", tool_name="reminder.create", mode="auto",
                tier="write",
            )
        )
    async with http_client() as client:
        call = await call_of(person)
        tried = await run(client, call, "reminder.create", {"text": "x", "when": "tomorrow at 7 am"})
    assert tried["status"] == "failed" and "yes" in tried["content"]
    assert await rows(CallBrief, person) == []


@pytest.mark.parametrize("when,word", [("kal 7 baje", "morning or evening"), ("tomorrow", "exact time"),
                                       ("jaldi", "not understood"), ("every hour", "at most daily")])
async def test_an_unclear_time_is_asked_about_before_the_readback(when, word):
    person = await ready_person()
    async with http_client() as client:
        call = await call_of(person)
        for tool, args in (("reminder.create", {"text": "x", "when": when}), ("wakeup.create", {"when": when})):
            asked = await run(client, call, tool, args)
            assert asked["status"] == "failed" and word in asked["content"]
    assert {(d, r) for _, d, r in await audit_of(person)} == {("denied", "unclear_arguments")}


async def test_a_yes_after_midnight_keeps_the_day_that_was_said():
    person = await ready_person()
    call, headers = await call_of(person, HINDI)
    token = headers["X-Call-Token"]
    midnight = (datetime.now(IST) + timedelta(days=2)).replace(hour=0, minute=0, second=0, microsecond=0)
    clock = FakeClock(midnight - timedelta(seconds=30))
    args = {"when": "kal shaam saat baje"}

    asked = await executor.execute(call, token, "wakeup.create", args, heard=[args["when"]], clock=clock)
    assert f"{midnight.day} {midnight:%B}, shaam 7 baje" in asked.readback
    assert "jagane ke liye" in asked.readback
    clock.advance(60)
    assert await executor.confirm(call, token, asked.confirmation_token, "haan ji", clock=clock) == "yes"
    done = await executor.execute(
        call, token, "wakeup.create", asked.arguments, confirmation_token=asked.confirmation_token, clock=clock
    )
    assert done.status == "ok", done
    (brief,) = await rows(CallBrief, person)
    assert brief.run_at == midnight.replace(hour=19)


async def test_just_after_midnight_kal_subah_is_the_coming_morning():
    person = await ready_person()
    call, headers = await call_of(person, HINDI)
    now = (datetime.now(IST) + timedelta(days=1)).replace(hour=0, minute=30, second=0, microsecond=0)
    asked = await executor.execute(
        call, headers["X-Call-Token"], "wakeup.create", {"when": "kal subah saat baje"},
        heard=["kal subah saat baje"], clock=FakeClock(now),
    )
    assert f"{now.day} {now:%B}, subah 7 baje" in asked.readback


async def test_without_a_verified_phone_the_caller_hears_why():
    person = await ready_person(verified=False)
    async with http_client() as client:
        call = await call_of(person)
        _, done = await run_confirmed(client, call, "wakeup.create", {"when": "tomorrow at 7 am"})
    assert done["status"] == "failed" and "no verified phone" in done["content"]


async def test_a_reminder_is_cancelled_by_its_words():
    person = await ready_person()
    async with http_client() as client:
        call = await call_of(person)

        async def scheduled() -> list[str]:
            return sorted(str(b.spec["context"]["facts"]) for b in await rows(CallBrief, person) if b.status == "scheduled")

        async def unclear(which: str) -> str:
            asked = await run(client, call, "reminder.cancel", {"which": which})
            assert asked["status"] == "failed", asked
            return asked["content"]

        assert "no reminder is set" in await unclear("gym")
        for text in ("gym bag", "gym fees", "call the bank"):
            await run_confirmed(client, call, "reminder.create", {"text": text, "when": "tomorrow at 7 pm"})
        await run_confirmed(client, call, "wakeup.create", {"when": "every day at 6 am"})

        assert "gym bag" in (listed := await unclear("gym")) and "gym fees" in listed and "bank" not in listed
        assert "call the bank" in await unclear("call mom")  # one shared word is not enough
        assert "gym bag" in await unclear("passport")  # what there is
        assert len(await scheduled()) == 4

        readback, done = await run_confirmed(client, call, "reminder.cancel", {"which": "gym fees reminder"})
        assert "gym fees, " in readback and "7:00 pm" in readback and done["status"] == "ok"
        readback, done = await run_confirmed(client, call, "reminder.cancel", {"which": "my wake-up call"})
        assert "wake-up call, every day" in readback and done["status"] == "ok"
        assert len(await scheduled()) == 2

        # Two with the same words are told apart by the line that was read out.
        await run_confirmed(client, call, "reminder.create", {"text": "gym bag", "when": "tomorrow at 9 pm"})
        line = next(x for x in (await unclear("gym bag")).splitlines() if "9:00 pm" in x).removeprefix("- ")
        readback, done = await run_confirmed(client, call, "reminder.cancel", {"which": line})
        assert "9:00 pm" in readback and done["status"] == "ok"


async def test_another_reminder_than_the_one_read_out_is_not_cancelled():
    person = await ready_person()
    async with http_client() as client:
        call = await call_of(person)
        await run_confirmed(client, call, "reminder.create", {"text": "gym", "when": "tomorrow at 7 pm"})
        asked = await run(client, call, "reminder.cancel", {"which": "gym"})
        (first,) = await rows(CallBrief, person)
        with scoped(person):
            async with session_scope() as session:
                await reminders.cancel(session, first.id, user_id=person.user_id)
                at = datetime.now(UTC) + timedelta(days=3)
                wanted = reminders.ReminderCreate(text="gym", run_at=at)
                await reminders.create(session, wanted, user_id=person.user_id)
        assert await answer(client, call, asked["confirmation_token"], "yes") == "yes"
        done = await run(client, call, "reminder.cancel", {"which": "gym"}, asked["confirmation_token"])
    assert done["status"] == "failed" and "changed" in done["content"]
    assert [b.status for b in await rows(CallBrief, person)] == ["cancelled", "scheduled"]


async def test_seven_is_seven_where_the_user_lives():
    person = await ready_person()
    async with system_session() as session:
        await session.execute(
            update(UserProfile).where(UserProfile.user_id == person.user_id).values(timezone="Asia/Dubai")
        )
    async with http_client() as client:
        call = await call_of(person, HINDI)  # the workspace is in India
        readback, done = await run_confirmed(client, call, "wakeup.create", {"when": "kal shaam saat baje"})
        assert "shaam 7 baje, Dubai ke samay se" in readback and "Dubai" in done["content"]
    (brief,) = await rows(CallBrief, person)
    assert brief.run_at.astimezone(ZoneInfo("Asia/Dubai")).hour == 19 and brief.tz == "Asia/Dubai"


@pytest.mark.parametrize("principal,zone", [("user", "Asia/Dubai"), ("unknown", "Asia/Kolkata")])
async def test_the_plan_has_the_zone_of_the_user_on_the_call(principal, zone):
    from control_plane.services.plans import attach_plan
    from core.config.schemas import AgentConfig

    person = await new_person(timezone="Asia/Dubai")
    call_id, _ = await new_call(person, principal=principal)
    async with system_session() as session:
        call = await session.get(Call, call_id)
        await attach_plan(session, call, AgentConfig(name="A"))
        assert call.call_metadata["plan"]["timezone"] == zone


async def test_a_stranger_gets_none_of_it():
    person = await ready_person()
    async with http_client() as client:
        for principal in ("unknown", "third_party"):
            call = await call_of(person, principal=principal)
            for tool, args in (
                ("note.search", {"query": "x"}), ("task.list", {}),
                ("reminder.create", {"text": "x", "when": "tomorrow at 7 am"}),
            ):
                assert (await run(client, call, tool, args))["status"] == "denied"


async def test_the_assistants_prompt_and_tools_stay_small():
    """They are sent on every turn, and Groq allows 7,000 tokens a minute. Without the two tools for
    the night they were 8,259 characters."""
    person = await ready_person()
    async with system_session() as session:
        own = await session.scalar(
            select(UserProfile.personal_agent_id).where(UserProfile.user_id == person.user_id)
        )
        await session.execute(update(Agent).where(Agent.id == own).values(config=assistant_config()))
    call_id, _ = await call_of(person, agent_id=own)
    with scoped(person):
        async with session_scope() as session:
            config = AgentConfig.model_validate(assistant_config())
            config = await plans.compile_config(session, await session.get(Call, call_id), config)
    schemas = ToolRegistry(config.tools, ToolExecutionContext(call_id="x")).schemas()
    assert {s["name"] for s in schemas} == {
        "note_add", "note_search", "task_add", "task_list", "task_complete", "reminder_create",
        "reminder_cancel", "wakeup_create", "confirm_action", "overnight_add", "overnight_report",
    }
    size = len(build_system_prompt(config, direction="web")) + len(json.dumps(schemas))
    assert size <= 5_500, size


@pytest.mark.parametrize("ahead", ["in one minute", "ek minute baad"])
async def test_a_reminder_for_the_next_minute_rings_on_time(open_line, ahead):
    person = await ready_person()
    async with http_client() as client:
        call = await call_of(person)
        _, done = await run_confirmed(client, call, "reminder.create", {"text": "Call Arshad", "when": ahead})
        assert done["status"] == "ok"
    (brief,) = await rows(CallBrief, person)
    assert timedelta(0) < brief.run_at - datetime.now(UTC) <= timedelta(minutes=2)
    assert brief.next_attempt_at == brief.run_at
    await park_other_dials()
    async with system_session() as session:
        await session.execute(update(CallBrief).where(CallBrief.id == brief.id).values(next_attempt_at=brief.run_at))
    clock = FakeClock(brief.run_at)
    with fake_telephony(clock=clock) as fake:
        await Dialer(clock=clock).drain()
        assert fake.sip_requests == [brief.target_phone]


async def test_a_wakeup_asked_for_in_a_call_rings_the_phone(open_line):
    """P-6: from the caller's words to the scheduler's dial, on the simulated line."""
    person = await ready_person()
    async with http_client() as client:
        call = await call_of(person, HINDI)
        readback, done = await run_confirmed(client, call, "wakeup.create", {"when": "do minute baad"})
        assert done["status"] == "ok" and "aapko jagane" in readback
    (brief,) = await rows(CallBrief, person)
    await park_other_dials()
    async with system_session() as session:
        await session.execute(update(CallBrief).where(CallBrief.id == brief.id).values(next_attempt_at=brief.run_at))

    clock = FakeClock(brief.run_at - timedelta(seconds=1))
    with fake_telephony(clock=clock) as fake:
        await Dialer(clock=clock).drain()
        assert fake.sip_requests == []
        clock.advance(2)
        await Dialer(clock=clock).drain()
        assert fake.sip_requests == [brief.target_phone]
    async with system_session() as session:
        dialled = (await session.execute(select(Call).where(Call.brief_id == brief.id))).scalar_one()
    assert dialled.direction == "outbound"
    prompt = str(dialled.call_metadata["plan"])
    assert "Wake them up" in prompt
