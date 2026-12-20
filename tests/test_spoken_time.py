"""A reminder is set for the time the caller said, whatever the model writes down.

Replays the first live one: "after three minutes around twelve fifty three" became
the example time of the tool's own description.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from control_plane.briefs import lifecycle
from control_plane.connectors import executor
from control_plane.connectors.registry import catalog, internal
from control_plane.db.models import Event
from control_plane.db.session import session_scope
from core.engine.tools import BUILTIN_TOOL_CONFIGS
from core.engine.tools.builtins import briefing, confirm, snooze
from core.nlp.heard import heard_minutes, heard_time, was_said
from core.nlp.timeparse import parse_time
from core.utils.clock import FakeClock
from tests.connector_kit import scoped
from tests.db import system_session
from tests.test_voxa_personal import call_of, ready_person

IST = "Asia/Kolkata"
NOW = datetime(2026, 12, 20, 12, 50, 20, tzinfo=ZoneInfo(IST))
ASKED = (
    "Okay, can you like remind me after three minutes around twelve fifty three, just call me, like I have to "
    "call Arshad Yadav. Can you just remind me, yeah?"
)
COPIED = "kal subah saat baje"


def at(hour: int, minute: int = 0, day: int = 20) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=ZoneInfo(IST))


@pytest.mark.parametrize("said,when", [
    (ASKED, at(12, 53)), ("after three minutes around twelve fifty three", at(12, 53)),
    ("in 5 minutes", at(12, 56)), ("in five minutes", at(12, 56)), ("5 minute baad", at(12, 56)),
    ("teen minute mein", at(12, 54)), ("पांच मिनट बाद", at(12, 56)), ("पाँच मिनट में", at(12, 56)),
    ("in twenty five minutes", at(13, 16)), ("in an hour, at 1 50", at(13, 50)),
    ("after three minutes at seven pm", None), ("in ten minutes, around three thirty", None),
])
def test_a_length_of_time_and_the_clock_may_both_be_said(said, when):
    found = parse_time(said, now=NOW, timezone=IST)
    assert (found.at if found else None) == when
    assert found is None or not found.ambiguous


@pytest.mark.parametrize("when,lines,expected", [
    # The live call. Nothing of the model's words was said, the caller's are clear.
    (COPIED, [ASKED, "Yeah, you got it right."], at(12, 53)),
    ("in 3 minutes", [ASKED], at(12, 53)), ("12:53 pm", [ASKED], at(12, 53)),
    ("after three minutes around twelve fifty three", [ASKED, "yes"], at(12, 53)),
    # Nobody said a time.
    (COPIED, ["Remind me to call Arshad."], None), (COPIED, [], None), ("in 5 minutes", ["hello"], None),
    # Said in pieces, and then corrected.
    ("tomorrow at 7 pm", ["Remind me tomorrow", "to call mom", "at 7 pm"], at(19, day=21)),
    ("kal shaam saat baje", ["kal saat baje uthana", "shaam"], at(19, day=21)),
    ("at 7 pm", ["Remind me at 7 pm", "no, make it 8 pm"], None),
    ("at 8 pm", ["Remind me at 7 pm", "no, make it 8 pm"], at(20)),
    ("tomorrow 3 pm", ["tomorrow", "3 pm"], at(15, day=21)),
    # Two things in one breath, and a time that is worked out from another.
    ("at 5 pm", ["Remind me at 5 pm to call mom and at 7 pm to call dad"], at(17)),
    ("4:45 pm", ["My meeting is at 5 pm, remind me fifteen minutes before"], None),
    # Converted by the model, and the same.
    ("7:30 pm", ["shaam saadhe saat baje yaad dilana"], at(19, 30)), ("in 1 hour", ["in an hour"], at(13, 51)),
    # A language the parser does not know: the read-back is the check.
    ("tomorrow at 7 am", ["நாளை காலை ஏழு மணிக்கு எழுப்புங்கள்"], at(7, day=21)),
])
def test_only_a_time_the_caller_said_counts(when, lines, expected):
    found = heard_time(when, lines, now=NOW, timezone=IST)
    assert (found.at if found else None) == expected


#: What people say, and the same time as a careful model writes it.
EVERYDAY = [
    ("das minute ke baad yaad dilana", "in 10 minutes"),
    ("remind me in about ten minutes", "in 10 minutes"),
    ("remind me in two minutes to take 2 tablets", "in 2 minutes"),
    ("5 minute baad ek goli leni hai", "in 5 minutes"),
    ("call me back in half an hour", "in 30 minutes"),
    ("remind me in an hour to drink water", "in 1 hour"),
    ("remind me after fifteen minutes to check the oven", "in 15 minutes"),
    ("in like twenty minutes please", "in 20 minutes"),
    ("could you ring me in around 45 minutes", "in 45 minutes"),
    ("remind me two hours from now to call 3 people", "in 2 hours"),
    ("wake me up at six tomorrow morning", "tomorrow at 6 am"),
    ("remind me tomorrow at 7 pm to call mom", "tomorrow at 7 pm"),
    ("at quarter past five in the evening remind me to leave", "5:15 pm"),
    ("tonight at nine remind me to take 2 tablets", "9 pm"),
    ("remind me at 4:30 pm that 3 people are coming", "4:30 pm"),
    ("set it for half past eight tonight", "8:30 pm"),
    ("remind me on Monday at 10 am to pay the bill", "Monday at 10 am"),
    ("every day at 8 am remind me to take my medicine", "every day at 8 am"),
    ("remind me at noon tomorrow", "tomorrow at 12 pm"),
    ("remind me day after tomorrow at 11 am", "day after tomorrow at 11 am"),
    ("kal subah saat baje uthana", "tomorrow at 7 am"),
    ("aaj shaam ko paanch baje yaad dilana", "today at 5 pm"),
    ("aadhe ghante baad phone karna", "in 30 minutes"),
    ("ek ghante ke baad yaad dila dena", "in 1 hour"),
    ("do ghante mein call karna", "in 2 hours"),
    ("raat ko nau baje dawai leni hai", "9 pm"),
    ("kal dopahar do baje meeting hai, yaad dilana", "tomorrow at 2 pm"),
    ("parso subah dus baje bank jana hai", "day after tomorrow at 10 am"),
    ("roz subah chhe baje uthana", "every day at 6 am"),
    ("saadhe saat baje shaam ko yaad dilana", "7:30 pm"),
    ("mujhe bees minute ke baad call karo do goli leni hai", "in 20 minutes"),
    ("sawa paanch baje shaam ko", "5:15 pm"),
    ("somvaar ko subah 9 baje yaad dilana", "Monday at 9 am"),
    ("pandrah minute baad teen logon ko phone karna hai", "in 15 minutes"),
    ("दस मिनट के बाद याद दिलाना", "in 10 minutes"),
    ("पाँच मिनट बाद एक गोली लेनी है", "in 5 minutes"),
    ("कल सुबह सात बजे उठाना", "tomorrow at 7 am"),
    ("आज शाम छह बजे फोन करना", "today at 6 pm"),
    ("आधे घंटे में याद दिलाना", "in 30 minutes"),
    ("एक घंटे बाद कॉल करना", "in 1 hour"),
    ("रात नौ बजे दो गोली लेनी है", "9 pm"),
    ("परसों दोपहर दो बजे याद दिलाना", "day after tomorrow at 2 pm"),
    ("रोज़ सुबह आठ बजे दवा याद दिलाना", "every day at 8 am"),
    ("साढ़े सात बजे शाम को याद दिलाना", "7:30 pm"),
    ("दो घंटे के बाद तीन लोगों को फोन करना है", "in 2 hours"),
    ("सोमवार को सुबह नौ बजे याद दिलाना", "Monday at 9 am"),
]


@pytest.mark.parametrize("said,model", EVERYDAY)
def test_everyday_requests_are_understood_and_never_replaced(said, model):
    right = parse_time(model, now=NOW, timezone=IST)
    minute = timedelta(minutes=1)
    heard = heard_time(model, [said], now=NOW, timezone=IST)
    assert heard and abs(heard.at - right.at) <= minute and heard.recurrence == right.recurrence
    assert not heard.ambiguous
    for invented in (COPIED, "in 25 minutes", "3:40 pm", "tomorrow at 11 pm"):
        found = heard_time(invented, [said], now=NOW, timezone=IST)
        assert found is None or abs(found.at - right.at) <= minute, invented


@pytest.mark.parametrize("when,said", [
    ("2 pm", "remind me at 7 pm to take 2 tablets"), ("at 3 pm", "remind me to call 3 people"),
    ("in 3 minutes", "remind me to call 3 people"), ("tomorrow at 2 am", "tomorrow night I take 2 tablets"),
    ("at 2", "do goli leni hai yaad dilana"), ("at 3", "तीन लोगों को फोन करना है"),
])
def test_a_number_of_things_is_no_time(when, said):
    assert heard_time(when, [said], now=NOW, timezone=IST) is None


def test_two_tablets_do_not_change_the_minutes():
    said = "remind me in five minutes to take 2 tablets"
    assert heard_time("in 2 minutes", [said], now=NOW, timezone=IST).at == at(12, 56)


@pytest.mark.parametrize("when,lines,expected", [
    ("in 10 minutes", ["Remind me to call mom", "ten minutes"], at(13, 1)),
    (COPIED, ["Remind me to call mom", "haan, das minute"], at(13, 1)),
    ("5 pm", ["Remind me to call mom", "5 baje"], at(17)), ("5 baje", ["Remind me", "5 baje"], at(17)),
    ("tomorrow 5 pm", ["Remind me tomorrow", "5 baje"], at(17, day=21)),
    ("tomorrow 7 am", ["wake me tomorrow at seven", "seven"], at(7, day=21)),
])
def test_the_answer_to_what_time_is_enough(when, lines, expected):
    found = heard_time(when, lines, now=NOW, timezone=IST)
    assert found.at == expected and not found.ambiguous


def test_what_is_unclear_stays_unclear():
    found = heard_time("tomorrow 7 pm", ["wake me tomorrow at seven"], now=NOW, timezone=IST)
    assert found is None or found.ambiguous


async def test_the_live_request_is_read_back_with_the_callers_time():
    person = await ready_person()
    call, headers = await call_of(person)
    token, clock = headers["X-Call-Token"], FakeClock(NOW)
    args = {"text": "Call Arshad Yadav", "when": COPIED}

    asked = await executor.execute(call, token, "reminder.create", args, heard=[ASKED], clock=clock)
    assert asked.status == "confirm" and "Sunday, 20 December, 12:53 pm" in asked.readback
    assert (await executor.confirm(call, token, asked.confirmation_token, "Yeah.", clock=clock)).value == "yes"
    done = await executor.execute(
        call, token, "reminder.create", asked.arguments, confirmation_token=asked.confirmation_token, clock=clock
    )
    assert done.status == "ok" and "12:53 pm" in done.content

    unsaid = await executor.execute(
        call, token, "reminder.create", args, heard=["Remind me to call Arshad."], clock=clock
    )
    assert unsaid.status == "failed" and "What time?" in unsaid.content and unsaid.readback is None
    due = {"title": "Rent", "due": COPIED}
    assert "What time?" in (await executor.execute(call, token, "task.add", due, heard=["rent"], clock=clock)).content


@pytest.mark.parametrize("answer", [None, "Hmm, what?", "No.", "Yes."])
async def test_a_call_that_ends_before_the_yes_is_reported(answer):
    person = await ready_person()
    call, headers = await call_of(person)
    token, clock = headers["X-Call-Token"], FakeClock(NOW)
    asked = await executor.execute(
        call, token, "reminder.create", {"text": "Call Arshad", "when": "at 7 pm"}, heard=["at 7 pm"], clock=clock
    )
    if answer:
        await executor.confirm(call, token, asked.confirmation_token, answer, clock=clock)
    if answer == "Yes.":
        await executor.execute(
            call, token, "reminder.create", asked.arguments, confirmation_token=asked.confirmation_token, clock=clock
        )
    for _ in range(2):  # the report may be sent again
        with scoped(person):
            async with session_scope() as session:
                await lifecycle.finalise(
                    session, call, status="completed", transcript=[{"speaker": "user", "text": "hello"}]
                )
    async with system_session() as session:
        told = list((await session.execute(
            select(Event.payload["title"].as_string()).where(
                Event.workspace_id == person.workspace_id, Event.type == "notification.created"
            )
        )).scalars())
    lost = answer in (None, "Hmm, what?")
    assert told == ["Reminder not set: the call ended before you confirmed"] * lost


@pytest.mark.parametrize("minutes,lines,expected", [
    (5, ["5 minute aur"], 5), (5, ["five more minutes"], 5), (20, ["5 minute aur"], 5), (10, ["later please"], None),
    (None, ["das minute baad"], 10), (5, ["paanch aur minute"], 5), (None, ["later", "I am busy"], None), (10, ["later", "ten"], 10),
    (30, ["aadhe ghante baad"], 30), (None, [], None),
])
def test_a_call_is_put_off_by_what_they_said(minutes, lines, expected):
    assert heard_minutes(minutes, lines, now=NOW) == expected


@pytest.mark.parametrize("when,lines,said", [
    (at(17, day=21), ["put lunch with Ravi in my calendar", "tomorrow at 5"], True),
    (at(17, day=21), ["kal shaam paanch baje Ravi se milna hai"], True),
    (at(15), ["some time between three and half past four"], True), (at(16, 30), ["between three and half past four"], True),
    (at(10, day=21), ["put lunch with Ravi in my calendar", "go ahead"], False),
    (at(10, day=21), ["tomorrow at 5 pm"], False), (at(17, 45), ["at 5 pm"], False),
    (at(3), ["mail 3 people"], False), (at(10), ["நாளை காலை பத்து மணிக்கு"], True), (at(10), [], False),
])
def test_a_time_on_a_list_for_the_night_was_said(when, lines, said):
    assert was_said(when, lines, now=NOW, timezone=IST) is said


def test_no_tool_gives_the_model_a_time_to_copy():
    """A model under pressure copies the example. Formats are described in words instead."""
    example = re.compile(
        r"\d{4}-\d{2}-\d{2}|\d{1,2}[:.]\d{2}|\b\d{1,2} ?(am|pm)\b|\bbaje\b|\bkal\b|\bsubah\b|\btomorrow at\b|\bo'clock\b|\bminute aur\b", re.I
    )
    offered = [(t.name, t.description, t.parameters) for c in [*catalog(), *internal()] for t in c.tools()]
    offered += [(name, c.description, c.json_schema) for name, c in BUILTIN_TOOL_CONFIGS.items()]
    own = (snooze.CONFIG, snooze.DONE_CONFIG, briefing.CONFIG, confirm.CONFIG)
    offered += [(c.name, c.description, [p.description for p in c.parameters]) for c in own]
    assert len(offered) > 20
    for name, description, schema in offered:
        found = example.search(f"{description} {json.dumps(schema, ensure_ascii=False, default=str)}")
        assert not found, (name, found)
