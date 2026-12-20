"""B5: what the owner sees of the business, and the daily summary (§11.2)."""

from __future__ import annotations

import itertools
import uuid
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, update

from control_plane.business import digest, queries
from control_plane.connectors.adapters.voxa_business import TITLE
from control_plane.db.models import Agent, Call, CallBrief, Contact, Event, Job, Lead, Task, UserProfile
from control_plane.db.session import session_scope
from control_plane.events.dispatcher import dispatch_once
from control_plane.events.outbox import emit
from control_plane.events.types import EventType
from control_plane.jobs import JobRunner
from control_plane.notify import jobs_for
from control_plane.notify.notices import notice_for
from control_plane.scheduler import features
from core.utils.clock import FakeClock
from tests.connector_kit import (
    API,
    PHONE,
    http_client,
    new_person,
    provider,  # noqa: F401
    run_confirmed,
    scoped,
    signed_in,
)
from tests.db import system_session
from tests.events import quiet  # noqa: F401
from tests.test_caller_actions import VISIT, caller
from tests.test_connector_google import connected, google_app  # noqa: F401

B = f"{API}/business"
IST = ZoneInfo("Asia/Kolkata")
#: A Wednesday, three in the afternoon.
NOW = datetime(2027, 3, 10, 15, 0, tzinfo=IST)
_numbers = itertools.count(919_000_000_000)


@pytest.fixture
def clock(monkeypatch) -> FakeClock:
    fake = FakeClock(NOW)
    for module in ("control_plane.business.digest", "control_plane.api.business"):
        monkeypatch.setattr(f"{module}.system_clock", fake)
    return fake


@pytest.fixture
async def owner(clock):
    person = await new_person(timezone="Asia/Kolkata")
    with signed_in(person):
        async with http_client() as client:
            client.person = person
            yield client


async def add(owner, row):
    row.workspace_id = owner.person.workspace_id
    async with system_session() as session:
        session.add(row)
        await session.flush()
        return row.id


async def call(owner, *, at=NOW, status="completed", direction="outbound", **fields) -> str:
    talked = status == "completed"
    fields = {"answered_at": at if talked else None, "principal": "third_party", "language": "hi-IN" if talked else None,
              "duration_s": 60.0 if talked else 0.0, **fields}
    return await add(owner, Call(
        id=str(uuid.uuid4()), direction=direction, status=status, created_at=at, phone_number="+919800000000", **fields
    ))


async def lead(owner, name="Asha", *, at=NOW, **fields) -> str:
    contact = await add(owner, Contact(id=str(uuid.uuid4()), name=name, phone_number=f"+{next(_numbers)}"))
    fields = {"temperature": "hot", "score": 80, "interactions": 1, "last_interaction_at": at, **fields}
    return await add(owner, Lead(id=str(uuid.uuid4()), contact_id=contact, created_at=at, **fields))


async def brief(owner, at, **fields) -> str:
    return await add(owner, CallBrief(
        id=str(uuid.uuid4()), kind="followup", target_phone="+919800000001", next_attempt_at=at,
        **{"status": "scheduled", "requested_purpose": "service", **fields},
    ))


async def get(owner, path):
    answer = await owner.get(f"{B}/{path}")
    assert answer.status_code == 200, answer.text
    return answer.json()


# -- home ---------------------------------------------------------------------


async def test_a_new_workspace_has_not_started(owner):
    home = await get(owner, "home")
    assert (home["started"], home["demo"], home["timezone"]) == (False, False, "Asia/Kolkata")
    # Trying an agent in the browser is not business yet.
    await call(owner, direction="web")
    assert not (await get(owner, "home"))["started"]


async def test_today_counts_calls_with_customers_only(owner):
    morning = NOW.replace(hour=0, minute=5)  # still yesterday in UTC
    demo = await brief(owner, None, self_demo=True, status="completed")
    personal = await add(owner, Agent(id=str(uuid.uuid4()), name="Mine", config={}))
    async with system_session() as session:
        await session.execute(update(UserProfile).where(
            UserProfile.workspace_id == owner.person.workspace_id).values(personal_agent_id=personal))
    await call(owner, at=morning)
    await call(owner, direction="inbound")
    await call(owner, status="no_answer")
    await call(owner, status="failed")  # our fault: it never rang
    await call(owner, outcome="voicemail")
    for fields in (
        {"at": morning - timedelta(minutes=10)}, {"principal": "user"}, {"redacted": True}, {"direction": "web"},
        {"brief_id": demo}, {"agent_id": personal},
    ):
        await call(owner, **fields)
    home = await get(owner, "home")
    assert home["today"] == {"calls": 5, "inbound": 1, "outbound": 4, "rang": 3, "answered": 1}
    assert home["started"] and not home["demo"]


async def test_the_people_to_get_back_to(owner):
    old = NOW - timedelta(days=3)
    call_id = await call(owner, at=old, direction="inbound")
    task = await add(owner, Task(user_id=owner.person.user_id, title=f"{TITLE}Is there a hostel?", call_id=call_id))
    await add(owner, Task(user_id=owner.person.user_id, title="Buy milk", call_id=call_id))
    waiting = await lead(owner, "Waiting", at=old)
    unreached = await lead(owner, "Unreached", no_answer_streak=1, temperature="warm", score=50)
    await lead(owner, "Today")
    for fields in (
        {"temperature": "cold"}, {"stage": "won"}, {"stage": "booked"}, {"followup_state": "paused"}, {"is_demo": True},
        {"next_followup_at": NOW + timedelta(hours=3)},
    ):
        await lead(owner, "Not missed", at=old, **fields)
    await brief(owner, NOW + timedelta(days=1), lead_id=await lead(owner, "Planned", at=old))

    home = await get(owner, "home")
    missed = home["missed"]
    assert [(m["reason"], m["id"]) for m in missed["items"]] == [
        ("callback", task), ("waiting", waiting), ("no_answer", unreached)
    ]
    assert missed["total"] == 3 and missed["items"][0]["question"] == "Is there a hostel?"
    assert home["hot_leads"]["total"] == 5  # open ones, whether or not somebody calls them
    assert [f["at"] for f in home["followups"]["items"]] == sorted(f["at"] for f in home["followups"]["items"])
    assert home["followups"]["total"] == 2

    assert (await owner.post(f"{B}/callbacks/{task}/done")).status_code == 204
    assert (await get(owner, "home"))["missed"]["total"] == 2


async def test_only_a_call_back_can_be_marked_done(owner):
    other = await add(owner, Task(user_id=owner.person.user_id, title="Buy milk"))
    assert (await owner.post(f"{B}/callbacks/{other}/done")).status_code == 404


async def test_a_lead_with_a_planned_call_is_one_follow_up(owner):
    at = NOW + timedelta(hours=2)
    await brief(owner, at, lead_id=await lead(owner, next_followup_at=at))
    await brief(owner, at, requested_purpose="personal_self")
    await brief(owner, at, paused_at=NOW)
    assert (await get(owner, "home"))["followups"]["total"] == 1


async def test_bookings_are_appointments_and_booked_leads(owner):
    with scoped(owner.person):
        async with session_scope() as session:
            for start in (NOW + timedelta(days=2), NOW + timedelta(days=1), NOW - timedelta(days=1)):
                await emit(session, EventType.APPOINTMENT_BOOKED, occurred_at=NOW - timedelta(days=2), payload={
                    "start": start.isoformat(), "caller_name": "Ravi", "phone_number": "+919811111111", "call_id": "c",
                })
            await emit(session, EventType.APPOINTMENT_BOOKED, occurred_at=NOW, payload={"start": "soon"})
    booked = await lead(owner, "Meera", stage="booked")
    found = (await get(owner, "home"))["bookings"]
    assert found["total"] == 3
    assert [(b["name"], b["lead_id"]) for b in found["items"]] == [("Ravi", None), ("Ravi", None), ("Meera", booked)]
    assert found["items"][0]["at"] < found["items"][1]["at"]


async def test_what_an_agent_books_for_a_caller_is_a_booking(provider):  # noqa: F811
    async with http_client() as client:
        _, person = await connected(provider, client, ["gcal"])
        booked_in = await caller(person)
        _, done = await run_confirmed(client, booked_in, "appointment.book", VISIT)
        assert done["status"] == "ok"
        stranger = await new_person()
        with signed_in(person):
            found = (await client.get(f"{B}/home")).json()["bookings"]
        with signed_in(stranger):
            theirs = (await client.get(f"{B}/home")).json()["bookings"]
    (shown,) = found["items"]
    assert (found["total"], theirs["total"]) == (1, 0)
    assert datetime.fromisoformat(shown["at"]) == datetime.fromisoformat(VISIT["start"])
    assert (shown["name"], shown["phone"], shown["purpose"]) == ("Asha Rao", PHONE, "Dental check-up")
    assert shown["call_id"] == booked_in[0]


async def test_with_only_self_demos_they_are_shown_and_named_so(owner):
    await call(owner, brief_id=await brief(owner, None, self_demo=True, status="completed"), principal="user")
    await lead(owner, "Me", is_demo=True)
    home = await get(owner, "home")
    assert (home["started"], home["demo"], home["today"]["calls"], home["hot_leads"]["total"]) == (True, True, 1, 1)
    await lead(owner, "Real")
    home = await get(owner, "home")
    assert (home["demo"], home["today"]["calls"], home["hot_leads"]["items"][0]["name"]) == (False, 0, "Real")


# -- analytics ----------------------------------------------------------------


async def test_figures_of_a_period(owner):
    for days, hour, fields in (
        (0, 10, {"cost_total": 0.5}), (0, 10, {"status": "no_answer"}), (1, 0, {"direction": "inbound", "cost_total": 0.25}),
        (6, 23, {"language": "en-IN", "cost_total": 0.25}), (7, 23, {}),
    ):
        await call(owner, at=(NOW - timedelta(days=days)).replace(hour=hour), **fields)
    await lead(owner, stage="booked")
    await lead(owner, stage="lost", at=NOW - timedelta(days=2))
    await lead(owner, stage="won", at=NOW - timedelta(days=30))
    await lead(owner, interactions=0)  # imported, and never called

    found = await get(owner, "analytics?days=7")
    assert (found["first_day"], found["last_day"]) == ("2027-03-04", "2027-03-10")
    assert found["totals"] == {"calls": 4, "inbound": 1, "outbound": 3, "rang": 3, "answered": 2}
    assert (found["answer_rate"], found["minutes"], found["cost_usd"]) == (0.6667, 3.0, 1.0)
    assert (found["leads"], found["converted"], found["conversion"], found["cost_per_lead_usd"]) == (2, 1, 0.5, 0.5)
    assert [d["calls"] for d in found["days"]] == [1, 0, 0, 0, 0, 1, 2]
    assert {h["hour"]: (h["calls"], h["answered"]) for h in found["hours"] if h["calls"]} == {
        0: (1, 1), 10: (2, 1), 23: (1, 1)
    }
    assert len(found["hours"]) == 24
    assert found["languages"] == [{"language": "hi-IN", "calls": 2}, {"language": "en-IN", "calls": 1}]


async def test_nothing_is_not_zero_percent(owner):
    found = await get(owner, "analytics")
    assert [found[k] for k in ("answer_rate", "conversion", "cost_per_lead_usd")] == [None] * 3
    assert found["languages"] == [] and len(found["days"]) == 30


# -- the daily summary ---------------------------------------------------------


async def happens(owner, type=EventType.CALL_ENDED, **payload) -> None:
    with scoped(owner.person):
        async with session_scope() as session:
            await emit(session, type, payload=payload, subject_type="call", subject_id="c")


async def work(clock) -> None:
    await dispatch_once([jobs_for, *features.consumers()], clock=clock)
    await JobRunner({digest.PLAN_JOB: digest.run_plan, digest.SEND_JOB: digest.run_send}, slots=1, clock=clock).drain()


async def digests(owner) -> list[Event]:
    async with system_session() as session:
        return list((await session.execute(select(Event).where(
            Event.workspace_id == owner.person.workspace_id, Event.type == EventType.DIGEST_READY
        ).order_by(Event.id))).scalars())


async def pending(owner) -> list[str]:
    async with system_session() as session:
        return list((await session.execute(select(Job.payload["day"].as_string()).where(
            Job.workspace_id == owner.person.workspace_id, Job.kind == digest.SEND_JOB, Job.status == "queued"
        ))).scalars())


@pytest.mark.usefixtures("quiet")
async def test_one_summary_a_day_at_eight_in_the_owners_evening(owner, clock):
    await call(owner)
    await lead(owner, "Asha")
    await happens(owner)
    await happens(owner)
    await work(clock)
    assert await pending(owner) == ["2027-03-10"] and not await digests(owner)

    clock.advance((NOW.replace(hour=20) - NOW).total_seconds() + 1)
    await work(clock)
    await work(clock)
    (event,) = await digests(owner)
    assert event.payload["calls"] == 1 and event.payload["hot_names"] == ["Asha"]
    assert {j.payload["channel"] for j in await sends(owner)} == {"telegram", "email"}

    # Nothing is coming up, and nothing happens the next day: no message.
    assert await pending(owner) == []
    # Late in the evening belongs to the next day's.
    await call(owner, at=clock.now())
    await happens(owner)
    await work(clock)
    assert await pending(owner) == ["2027-03-11"]


@pytest.mark.usefixtures("quiet")
async def test_an_owner_who_moved_west_gets_it_at_eight_there(owner, clock):
    await call(owner)
    await happens(owner)
    await work(clock)
    async with system_session() as session:
        await session.execute(update(UserProfile).where(
            UserProfile.workspace_id == owner.person.workspace_id).values(timezone="Europe/London"))
    clock.set(NOW.replace(hour=20, minute=1))
    await work(clock)
    assert not await digests(owner) and await pending(owner) == ["2027-03-10"]
    clock.set(datetime(2027, 3, 10, 20, 1, tzinfo=ZoneInfo("Europe/London")))
    await work(clock)
    (event,) = await digests(owner)
    assert (event.payload["day"], event.payload["calls"]) == ("2027-03-10", 1)


async def sends(owner) -> list[Job]:
    async with system_session() as session:
        uid = select(Event.id).where(
            Event.workspace_id == owner.person.workspace_id, Event.type == EventType.DIGEST_READY)
        wanted = (await session.execute(uid)).scalars().all()
        jobs = (await session.execute(select(Job).where(
            Job.workspace_id == owner.person.workspace_id, Job.kind == "notify.send"))).scalars()
        return [j for j in jobs if j.payload["event_id"] in wanted]


@pytest.mark.usefixtures("quiet")
async def test_a_summary_comes_on_a_quiet_day_before_a_planned_call(owner, clock):
    await brief(owner, NOW + timedelta(days=2))
    await happens(owner)
    await work(clock)
    for day in range(3):
        clock.set(NOW.replace(hour=20, minute=1) + timedelta(days=day))
        await work(clock)
    sent = [e.payload for e in await digests(owner)]
    assert [(e["day"], e["calls"], e["followups"]) for e in sent] == [("2027-03-11", 0, 1)]


@pytest.mark.usefixtures("quiet")
async def test_switched_off_means_off(owner, clock):
    async with system_session() as session:
        await session.execute(update(UserProfile).where(UserProfile.workspace_id == owner.person.workspace_id).values(
            notify_prefs={"email": False, "muted": ["payment.received"]}))
    assert (await get(owner, "digest"))["enabled"]
    assert (await get(owner, "digest"))["at"] == "20:00"
    off = await owner.put(f"{B}/digest", json={"enabled": False, "language": "hi"})
    assert (off.json()["enabled"], off.json()["language"]) == (False, "hi")
    await call(owner)
    await happens(owner)
    await work(clock)
    clock.advance(6 * 3600)
    await work(clock)
    assert not await digests(owner)
    await owner.put(f"{B}/digest", json={"enabled": True, "language": "hi"})
    async with system_session() as session:
        kept = (await session.execute(select(UserProfile.notify_prefs).where(
            UserProfile.workspace_id == owner.person.workspace_id))).scalar_one()
    assert kept == {"email": False, "muted": ["payment.received"], "language": "hi"}


@pytest.mark.usefixtures("quiet")
async def test_after_a_long_outage_yesterdays_summary_is_not_sent(owner, clock):
    await call(owner)
    await happens(owner)
    await work(clock)
    clock.advance(24 * 3600)
    await work(clock)
    assert not await digests(owner)


def test_the_words_of_a_summary():
    figures = {"day": "2027-03-10", "calls": 12, "inbound": 4, "rang": 8, "answered": 0, "hot_leads": 2,
               "hot_names": ["Asha {x}", "+9198"], "missed": 0, "appointments": 1}
    english = notice_for(Event(type=EventType.DIGEST_READY, payload={**figures, "language": "en"}))
    assert english.title == "Your business on 10 March"
    assert "Calls: 12 (4 incoming)\nAnswered: 0 of 8 outgoing calls\nHot leads: 2 (Asha {x}, +9198)" in english.body
    assert "Waiting" not in english.body and "Appointments in the next 24 hours: 1" in english.body
    hindi = notice_for(Event(type=EventType.DIGEST_READY, payload={**figures, "language": "hi"}))
    assert hindi.title == "10 मार्च को आपका कारोबार" and "कॉल: 12 (4 आईं)" in hindi.body
    assert notice_for(Event(type=EventType.DIGEST_READY, payload={})) is None


# -- one workspace's figures are its own -----------------------------------------


async def test_another_workspace_sees_and_gets_nothing(owner, clock):
    await call(owner)
    await lead(owner, "Asha")
    stranger = await new_person()
    with signed_in(stranger):
        home = (await owner.get(f"{B}/home")).json()
        figures = (await owner.get(f"{B}/analytics")).json()
        await owner.put(f"{B}/digest", json={"enabled": False})
    assert not home["started"] and (figures["totals"]["calls"], figures["leads"]) == (0, 0)
    with signed_in(owner.person):
        assert (await get(owner, "digest"))["enabled"]
    with scoped(stranger):
        async with session_scope() as session:
            facts, coming = await digest.summary(session, await queries.owner(session), NOW.date())
    assert (facts, coming) == ({}, False)
