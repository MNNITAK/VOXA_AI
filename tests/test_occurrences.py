"""What a change of a series does to the call it has already made (ARCHITECTURE §5.5).

The table is the one in the architecture. A daily call at 12:00 is made at 11:52;
somebody changes the series while its call is in one of seven states, and then the
clock runs to 13:30, minute by minute. Busy lines are tried again after 10 minutes.
"""

from __future__ import annotations

import itertools
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select

from control_plane.briefs import service
from control_plane.db.models import CallBrief, Event
from control_plane.db.session import session_scope
from control_plane.scheduler import dialer, reconciler
from control_plane.scheduler.dialer import Dialer
from control_plane.scheduler.journal import DatabaseJournal
from control_plane.scheduler.reconciler import reconcile_once
from control_plane.scheduler.recurrence import materialise_once
from control_plane.sim import Dial, Outcome, fake_telephony
from control_plane.tenancy import with_scope
from tests.db import system_session
from tests.test_scheduler import (  # noqa: F401 - the fixtures are used by name
    HEARD,
    IST,
    NOON,
    CancelAt,
    _ready,
    attempts_of,
    brief_of,
    cancel,
    change,
    clock,
    make_series,
    make_workspace,
    occurrences,
    report,
)

OLD, NEW = "+919811111111", "+919822222222"
EDITS = ("content", "number", "later", "earlier", "number+later", "pause", "cancel")
#: state -> the calls for each of EDITS. "new": the number, or for "content" the words.
TABLE = {
    "waiting": ("12:00 new", "12:00 new", "13:00 old", "12:00 old", "13:00 new", "", ""),
    "moved by hand, before 12:00": ("12:20 new", "12:20 new", "12:20 old", "12:20 old", "12:20 new", "", ""),
    "moved by hand, after 12:00": ("12:20 new", "12:20 new", "12:20 old", "12:20 old", "12:20 new", "", ""),
    "claimed before SIP": ("12:00 old", "12:00 new", "13:00 old", "12:00 old", "13:00 new", "", ""),
    "ringing": (
        "12:00 old, 12:10 new", "12:00 old, 12:10 new", "12:00 old, 12:10 old", "12:00 old, 12:10 old",
        "12:00 old, 12:10 new", "12:00 old", "12:00 old",
    ),
    "waiting for retry": (
        "12:00 old, 12:10 new", "12:00 old, 12:10 new", "12:00 old, 12:10 old", "12:00 old, 12:10 old",
        "12:00 old, 12:10 new", "12:00 old", "12:00 old",
    ),
    "finished": ("12:00 old",) * 7,
}
CELLS = [(state, edit, calls) for state, row in TABLE.items() for edit, calls in zip(EDITS, row, strict=True)]


async def patch(place, brief_id: str, clock, **changes) -> None:  # noqa: F811
    """``PATCH /briefs/{id}``; ``at`` is the new ``run_at``."""
    with with_scope(place[0]):
        async with session_scope() as session:
            row = await session.get(CallBrief, brief_id)
            if at := changes.pop("at", None):
                changes["schedule"] = {**row.spec["schedule"], "run_at": at.isoformat()}
            await service.update(
                session, brief_id, {"agent_id": place[1], **changes}, version=row.version, clock=clock
            )
    await change(brief_id, clock)  # stamped with the test's clock


async def apply(place, series: str, clock, edit: str) -> None:  # noqa: F811
    later, earlier = NOON + timedelta(hours=1), NOON - timedelta(hours=1)
    if edit == "cancel":
        await cancel(place, series, clock)
    elif edit == "pause":
        with with_scope(place[0]):
            async with session_scope() as session:
                await service.pause(session, series, clock=clock)
    else:
        await patch(place, series, clock, **{
            "content": {"objective": "New words."},
            "number": {"target": {"phone": NEW}},
            "later": {"at": later},
            "earlier": {"at": earlier},
            "number+later": {"at": later, "target": {"phone": NEW}},
        }[edit])


async def series_at_noon(place, **values) -> str:
    return await make_series(
        place, "FREQ=DAILY", NOON, kind="followup", target_phone=OLD,
        spec={"schedule": {"timezone": IST, "recurrence": "FREQ=DAILY", "run_at": NOON.isoformat(),
                           "retries": {"max": 3, "backoff_s": [600], "only_if": ["busy"]}}}, **values,
    )


@pytest.mark.parametrize("state,edit,calls", CELLS, ids=[f"{s}-{e}" for s, e, _ in CELLS])
async def test_what_an_edit_does_to_a_call_that_is_made(monkeypatch, clock, state, edit, calls):  # noqa: F811
    place = await make_workspace(number=True)
    series = await series_at_noon(place)
    clock.advance(-480)
    assert await materialise_once(clock=clock) == 1
    (occurrence,) = await occurrences(series)
    acted, rang = [], []

    async def act() -> None:
        if not acted:
            acted.append(clock.now())
            await apply(place, series, clock, edit)

    if state == "claimed before SIP":

        async def late() -> None:
            if not acted:
                clock.advance(10)
                await act()

        monkeypatch.setattr(
            dialer, "DatabaseJournal",
            lambda **kw: CancelAt(DatabaseJournal(**kw), "after:still_wanted", late),
        )
    when = {"waiting": -8, "moved by hand, before 12:00": -5, "moved by hand, after 12:00": 5,
            "waiting for retry": 3, "finished": 5}.get(state)
    outcome = Outcome.ANSWERED if state == "finished" else Outcome.BUSY if "rings" in state else None
    outcome = outcome or (Outcome.BUSY if state in ("ringing", "waiting for retry") else Outcome.ANSWERED)

    with fake_telephony(clock=clock, default=Dial(outcome, ring_s=0)) as fake:
        ringing = fake._ring

        async def ring(room, dial, journal):
            new = room.plan.phone == NEW or "New words." in room.plan.extra_context
            at = clock.now().astimezone(ZoneInfo(IST))
            rang.append(f"{at:%H:%M} {'new' if new else 'old'}")
            if state == "ringing":
                await act()
            if len(rang) > 1:  # the retry is answered
                return 200
            return await ringing(room, dial, journal)

        fake._ring = ring
        if state.startswith("moved"):
            await patch(place, occurrence.id, clock, at=NOON + timedelta(minutes=20))
        for minute in range(-8, 91):
            clock.set(max(NOON + timedelta(minutes=minute), clock.now()))
            if minute == when:
                await act()
            await materialise_once(clock=clock)
            await Dialer(clock=clock).drain()
            if state == "finished" and minute == 1:
                await report(occurrence.id, clock, transcript=HEARD, answered_at=clock.now())

    assert acted and rang == [call for call in calls.split(", ") if call]
    row = await brief_of(series)
    assert (row.status, row.paused_at is not None) == ("cancelled" if edit == "cancel" else "scheduled", edit == "pause")
    if edit not in ("pause", "cancel"):
        hour = {"later": 13, "number+later": 13, "earlier": 11}.get(edit, 12)
        assert row.next_attempt_at == NOON.replace(hour=hour) + timedelta(days=1), "tomorrow's is not touched"
        assert len(await occurrences(series)) == 1
        assert await notices(occurrence.id) == []


async def notices(brief_id: str) -> list[str]:
    async with system_session() as session:
        found = await session.execute(
            select(Event.payload).where(Event.subject_id == brief_id, Event.type == "notification.created")
        )
        return [payload["title"] for payload in found.scalars()]


async def test_the_owner_hears_of_a_call_that_the_new_rule_has_no_day_for(clock):  # noqa: F811
    """NOON is a Monday."""
    place = await make_workspace(number=True)
    series = await series_at_noon(place)
    clock.advance(-480)
    await materialise_once(clock=clock)
    schedule = {**(await brief_of(series)).spec["schedule"], "recurrence": "FREQ=WEEKLY;BYDAY=TU"}
    await patch(place, series, clock, schedule=schedule)
    ((occurrence),) = await occurrences(series)
    assert (occurrence.status, occurrence.failure_reason) == ("cancelled", "SERIES_CHANGED")
    assert await notices(occurrence.id) == ["A planned call was dropped"]
    assert (await brief_of(series)).next_attempt_at == NOON + timedelta(days=1)


@pytest.mark.parametrize("start_tomorrow", [False, True])
async def test_a_call_that_is_not_made_yet_stays_today_if_its_new_time_has_passed(clock, start_tomorrow):  # noqa: F811
    place = await make_workspace(number=True)
    series = await series_at_noon(place)
    clock.advance(-1800)
    assert await materialise_once(clock=clock) == 0
    await patch(place, series, clock, at=NOON - timedelta(hours=1) + timedelta(days=start_tomorrow))
    assert [b.run_at for b in await occurrences(series)] == [NOON]
    assert (await brief_of(series)).next_attempt_at == NOON + timedelta(hours=23)


async def test_an_edit_there_and_back_and_a_due_call_after_an_outage_lose_nothing(clock):  # noqa: F811
    place = await make_workspace(number=True)
    series, late = await series_at_noon(place), await series_at_noon(place)
    clock.advance(60)  # the scheduler was away at noon
    await patch(place, late, clock, objective="New words.")
    clock.advance(-540)
    await materialise_once(clock=clock)
    for at in (NOON + timedelta(hours=1), NOON, NOON + timedelta(hours=1), NOON):
        await patch(place, series, clock, at=at)
        await materialise_once(clock=clock)
    assert [(b.run_at, b.next_attempt_at, b.status) for b in await occurrences(series)] == [(NOON, NOON, "scheduled")]
    clock.advance(540)
    await materialise_once(clock=clock)
    assert [b.run_at for b in await occurrences(late)] == [NOON]


async def test_a_number_changed_for_one_call_alone_survives_other_edits(clock):  # noqa: F811
    place = await make_workspace(number=True)
    series = await series_at_noon(place)
    clock.advance(-480)
    await materialise_once(clock=clock)
    (occurrence,) = await occurrences(series)
    own = "+919833333333"
    await patch(place, occurrence.id, clock, target={"phone": own})
    await patch(place, series, clock, objective="New words.")
    row = await brief_of(occurrence.id)
    assert (row.target_phone, row.spec["target"]["phone"], row.spec["objective"]) == (own, own, "New words.")
    await patch(place, series, clock, target={"phone": NEW})
    row = await brief_of(occurrence.id)
    assert (row.target_phone, row.spec["target"]["phone"]) == (NEW, NEW)


async def test_a_paused_series_that_is_resumed_rings_at_its_next_time(clock):  # noqa: F811
    place = await make_workspace(number=True)
    early, late = await series_at_noon(place), await series_at_noon(place)
    clock.advance(-480)
    await materialise_once(clock=clock)
    for series, minutes in ((early, 3), (late, 12)):
        await apply(place, series, clock, "pause")
        clock.set(NOON + timedelta(minutes=minutes - 8))
        with with_scope(place[0]):
            async with session_scope() as session:
                await service.resume(session, series)
        await change(series, clock)
    await materialise_once(clock=clock)
    assert [b.status for b in await occurrences(early)] == ["cancelled"] or len(await occurrences(early)) == 2
    assert (await brief_of(late)).next_attempt_at == NOON + timedelta(days=1)


async def test_rooms_that_a_pass_had_no_time_for_are_deleted_by_the_next(monkeypatch, clock):  # noqa: F811
    place = await make_workspace()
    monkeypatch.setattr(reconciler, "_left_over", {})
    monkeypatch.setattr(reconciler, "ROOMS_S", 0.0)
    rooms = []
    from control_plane.db.models import Call

    async with system_session() as session:
        for number in range(3):
            rooms.append(f"left-{clock.now().timestamp()}-{number}")
            session.add(Call(
                workspace_id=place[0], agent_id=place[1], direction="web", status="in_progress", room_name=rooms[-1],
                started_at=clock.now() - timedelta(hours=3),
            ))
    asked, works = [], itertools.chain([False], itertools.repeat(True))

    class Rooms:
        async def room_exists(self, room):
            return True

        async def hangup(self, room):
            asked.append(room)
            return next(works)

    await reconcile_once(rooms=Rooms(), clock=clock)
    assert not set(asked) & set(rooms) and set(reconciler._left_over) >= set(rooms)
    await reconcile_once(rooms=Rooms(), clock=clock)
    await reconcile_once(rooms=Rooms(), clock=clock)
    assert all(asked.count(room) in (1, 2) for room in rooms) and len([r for r in asked if r in rooms]) == 4
    assert not set(reconciler._left_over) & set(rooms)


def test_the_architecture_has_the_same_table():
    from pathlib import Path

    text = (Path(__file__).parent.parent / "docs/ARCHITECTURE.md").read_text()
    for state, row in TABLE.items():
        line = next(line for line in text.splitlines() if line.startswith(f"| {state} |"))
        assert [cell.strip() for cell in line.split("|")[2:-1]] == [calls or "none" for calls in row]
    assert datetime.fromisoformat("2026-01-05T12:00:00+05:30") == NOON
