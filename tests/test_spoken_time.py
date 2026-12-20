"""A reminder is set for the time the caller said, whatever the model writes down.

Replays the first live one: "after three minutes around twelve fifty three" became
the example time of the tool's own description.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from control_plane.briefs import lifecycle
from control_plane.connectors import executor
from control_plane.connectors.registry import catalog, internal
from control_plane.db.models import Event
from control_plane.db.session import session_scope
from core.engine.tools import BUILTIN_TOOL_CONFIGS
from core.nlp.heard import heard_time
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


def test_no_tool_gives_the_model_a_time_to_copy():
    """A model under pressure copies the example. Formats are described in words instead."""
    example = re.compile(
        r"\d{4}-\d{2}-\d{2}|\d{1,2}[:.]\d{2}|\b\d{1,2} ?(am|pm)\b|\bbaje\b|\bkal\b|\bsubah\b|\btomorrow at\b|\bo'clock\b", re.I
    )
    offered = [(t.name, t.description, t.parameters) for c in [*catalog(), *internal()] for t in c.tools()]
    offered += [(name, c.description, c.json_schema) for name, c in BUILTIN_TOOL_CONFIGS.items()]
    assert len(offered) > 20
    for name, description, schema in offered:
        found = example.search(f"{description} {json.dumps(schema, ensure_ascii=False, default=str)}")
        assert not found, (name, found)
