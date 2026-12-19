"""What a business agent may do for callers (B7): appointments and payment links. No provider was contacted."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from pydantic import ValidationError
from sqlalchemy import select

from control_plane.connectors import compile as compiler
from control_plane.connectors import registry
from control_plane.connectors.adapters import gcal
from control_plane.db.models import Call, Event, ToolPolicy
from control_plane.notify.notices import notice_for
from core.config.schemas import AgentConfig, CallerActionsConfig
from tests.connector_kit import (
    PHONE,
    add_account,
    answer,
    http_client,
    new_call,
    new_person,
    no_links_today,  # noqa: F401
    provider,  # noqa: F401
    run,
    run_confirmed,
)
from tests.db import system_session
from tests.test_connector_google import RAHULS, connected, event, google_app  # noqa: F401

#: A Friday one to two weeks ahead: appointments can be made for 60 days.
DAY = next(
    d for n in range(7, 14) if (d := datetime.now(timezone.utc) + timedelta(days=n)).weekday() == 4
)


def at(clock: str, offset: str = "+05:30") -> str:
    return f"{DAY:%Y-%m-%d}T{clock}:00{offset}"


BOOKING = ["appointment.find_times", "appointment.book"]
VISIT = {"start": at("11:00"), "caller_name": "Asha Rao", "purpose": "Dental check-up"}


async def caller(person, tools=BOOKING, phone=PHONE, **actions):
    config = {"third_party_tools": tools, "caller_actions": {"booking_days": list(range(7)), **actions}}
    return await new_call(
        person, principal="third_party", direction="inbound", phone_number=phone, call_metadata={"plan": {"agent_config": config}}
    )


async def events_of(person, kind="appointment.booked"):
    async with system_session() as session:
        stmt = select(Event).where(Event.workspace_id == person.workspace_id, Event.type == kind)
        return list((await session.execute(stmt)).scalars())


# --------------------------------------------------------------------------- #
#  Appointments
# --------------------------------------------------------------------------- #


async def test_a_caller_hears_free_times_and_books_one_once(provider):  # noqa: F811
    private = [event("e1", at("10:00"), at("11:00"), "Secret surgery", description="private words")]
    async with http_client() as client:
        fake, person = await connected(provider, client, ["gcal"], events=private)
        call = await caller(person)
        offer = (await run(client, call, "appointment.find_times", {"day": f"{DAY:%Y-%m-%d}"}))["content"]
        assert "Secret" not in offer and "private" not in offer and "busy" not in offer.lower()
        assert at("10:00") not in offer and at("10:30") not in offer and at("11:00") in offer
        assert offer.count("(start: ") <= gcal.MAX_OFFERED and "not_before" in offer
        late = (await run(
            client, call, "appointment.find_times", {"day": f"{DAY:%Y-%m-%d}", "not_before": "17:00"}
        ))["content"]
        assert late.count("(start: ") == 2 and at("17:30") in late

        readback, booked = await run_confirmed(client, call, "appointment.book", VISIT)
        assert "Asha Rao" in readback and "11:00 am to 11:30 am" in readback and "Dental check-up" in readback
        assert booked["status"] == "ok" and "11:00 am" in booked["content"]
        _, again = await run_confirmed(client, call, "appointment.book", VISIT)
        assert "already booked" in again["content"]
        (made,) = [e for e in fake.events.values() if "Dental" in e["summary"]]
        assert made["start"] == {"dateTime": at("11:00")} and PHONE in made["description"]

        # The next caller is told it is gone, and not by whom.
        other = await caller(person)
        assert at("11:00") not in (
            await run(client, other, "appointment.find_times", {"day": f"{DAY:%Y-%m-%d}"})
        )["content"]
        _, refused = await run_confirmed(client, other, "appointment.book", VISIT)
        assert refused["status"] == "failed" and "just been taken" in refused["content"]
        assert "Asha" not in refused["content"]

    (told,) = await events_of(person)
    assert told.payload["caller_name"] == "Asha Rao" and told.payload["call_id"] == call[0]
    notice = notice_for(told, "Asia/Kolkata")
    assert "11:00 IST" in notice.title and "Asha Rao" in notice.body and PHONE in notice.body


async def test_two_callers_who_say_yes_at_once_get_one_appointment(provider, monkeypatch):  # noqa: F811
    async with http_client() as client:
        fake, person = await connected(provider, client, ["gcal"])

        async def nothing_yet(*_a, **_k):  # both looked before either had booked
            return []

        monkeypatch.setattr(gcal, "_events", nothing_yet)
        calls = [await caller(person), await caller(person)]
        results = await asyncio.gather(
            *(run_confirmed(client, c, "appointment.book", VISIT) for c in calls)
        )
        assert sorted(r["status"] for _, r in results) == ["failed", "ok"]
        assert len(fake.events) == 1 and len(await events_of(person)) == 1

        # Cancelled by the owner, the time can be booked again.
        next(iter(fake.events.values()))["status"] = "cancelled"
        _, booked = await run_confirmed(client, await caller(person), "appointment.book", VISIT)
        assert booked["status"] == "ok" and len(fake.events) == 2


async def test_a_lost_answer_is_not_a_second_booking_and_the_owner_is_told(provider):  # noqa: F811
    async with http_client() as client:
        fake, person = await connected(provider, client, ["gcal"])
        call = await caller(person)

        def broken(method, after=False):
            def handler(request):
                if request.method != method:
                    return fake(request)
                if after:
                    fake(request)
                return httpx.Response(503)
            return handler

        provider.handler = broken("GET")
        _, result = await run_confirmed(client, call, "appointment.book", VISIT)
        assert result["status"] == "failed" and "may have" not in result["content"]
        provider.handler = broken("POST", after=True)
        _, result = await run_confirmed(client, call, "appointment.book", VISIT)
        assert result["status"] == "unknown" and await events_of(person) == []
        (told,) = await events_of(person, "notification.created")  # the owner has to look
        notice = notice_for(told, "Asia/Kolkata")
        assert "calendar" in notice.body and "Asha Rao" in notice.body and "telegram" in notice.channels
        provider.handler = fake
        _, result = await run_confirmed(client, call, "appointment.book", VISIT)
        assert "already booked" in result["content"] and len(fake.events) == 1
        assert len(await events_of(person)) == 1


async def test_only_the_hours_the_owner_set(provider):  # noqa: F811
    async with http_client() as client:
        fake, person = await connected(provider, client, ["gcal"])
        other_day = (DAY.weekday() + 1) % 7
        shut = await caller(person, booking_days=[other_day])
        offer = (await run(client, shut, "appointment.find_times", {"day": f"{DAY:%Y-%m-%d}"}))["content"]
        assert f"{DAY + timedelta(days=1):%Y-%m-%d}T" in offer and at("11:00") not in offer
        assert "Nothing is free on" in offer
        call = await caller(person, booking_opens="11:00", booking_closes="12:00", booking_minutes=60)
        for start, why in (
            (at("11:30"), "not one of the appointment times"), (at("12:00"), "not one of the appointment times"),
            ("2020-01-01T11:00:00+05:30", "already passed"), ("2099-01-01T11:00:00+05:30", "60 days ahead"),
        ):
            refused = await run(client, call, "appointment.book", {**VISIT, "start": start})
            assert refused["status"] == "failed" and why in refused["content"]
        # The same moment on another clock is the same time.
        _, booked = await run_confirmed(client, call, "appointment.book", {**VISIT, "start": at("05:30", "Z")})
        assert booked["status"] == "ok" and len(fake.events) == 1


async def test_one_caller_cannot_fill_the_calendar(provider):  # noqa: F811
    async with http_client() as client:
        fake, person = await connected(provider, client, ["gcal"])
        call = await caller(person)
        for hour in range(11, 11 + gcal.BOOKINGS_PER_CALL):
            await run_confirmed(client, call, "appointment.book", {**VISIT, "start": at(f"{hour}:00")})
            for made in fake.events.values():  # moved to another calendar entry, so the number has none
                made.pop("extendedProperties", None)
        refused = await run(client, call, "appointment.book", {**VISIT, "start": at("16:00")})
        assert refused["status"] == "failed" and "one call" in refused["content"]
        assert len(fake.events) == gcal.BOOKINGS_PER_CALL


async def test_a_number_may_hold_two_future_bookings_with_an_agent(provider):  # noqa: F811
    async with http_client() as client:
        fake, person = await connected(provider, client, ["gcal"])
        for clock in ("11:00", "12:00"):
            _, booked = await run_confirmed(client, await caller(person), "appointment.book", {**VISIT, "start": at(clock)})
            assert booked["status"] == "ok"
        third = {**VISIT, "start": at("13:00")}
        _, refused = await run_confirmed(client, await caller(person), "appointment.book", third)
        assert refused["status"] == "failed" and "two appointments" in refused["content"]
        next(iter(fake.events.values()))["status"] = "cancelled"
        assert (await run_confirmed(client, await caller(person), "appointment.book", third))[1]["status"] == "ok"


async def test_an_agent_books_only_so_many_a_day(provider):  # noqa: F811
    async with http_client() as client:
        fake, person = await connected(provider, client, ["gcal"])
        calls = [await caller(person, phone=f"+9198000001{n:02}", bookings_per_day=2) for n in range(5)]
        results = await asyncio.gather(*(
            run_confirmed(client, c, "appointment.book", {**VISIT, "start": at(f"{11 + n}:00")})
            for n, c in enumerate(calls)
        ))
        assert [r["status"] for _, r in results].count("ok") == 2 and len(fake.events) == 2
    assert CallerActionsConfig().bookings_per_day == 20


@pytest.mark.parametrize("connector", ["gcal", "*"])
async def test_a_callers_action_is_always_read_back(provider, connector):  # noqa: F811
    """"Without asking" is the owner's convenience, not a stranger's."""
    async with http_client() as client:
        fake, person = await connected(provider, client, ["gcal"])
        async with system_session() as session:
            session.add(ToolPolicy(
                workspace_id=person.workspace_id, user_id=person.user_id, connector_id=connector,
                tool_name="*" if connector == "gcal" else "tier:write", tier="write", mode="auto",
            ))
        asked = await run(client, await caller(person), "appointment.book", VISIT)
        assert asked["status"] == "confirm" and not fake.events
        own = {"title": "Mine", "start": at("15:00"), "end": at("16:00")}
        assert (await run(client, await new_call(person), "calendar.create_event", own))["status"] == "ok"


async def test_a_no_books_nothing(provider):  # noqa: F811
    async with http_client() as client:
        fake, person = await connected(provider, client, ["gcal"])
        call = await caller(person)
        asked = await run(client, call, "appointment.book", VISIT)
        assert await answer(client, call, asked["confirmation_token"], "Nahi, rehne do") == "no"
        assert (await run(client, call, "appointment.book", VISIT, asked["confirmation_token"]))["status"] == "failed"
        assert not fake.events and await events_of(person) == []


# --------------------------------------------------------------------------- #
#  Strangers
# --------------------------------------------------------------------------- #


#: What every business agent has without being asked (B1).
OURS = {"knowledge.search", "callback.request"}


async def test_callers_never_reach_private_data_whatever_the_agent_lists(provider):  # noqa: F811
    """Every tool of every connector, all of them named in the agent's settings."""
    tools = {t.name: t for cls in registry.CONNECTORS.values() if cls.built for t in cls().tools()}
    for ours in OURS:  # approved facts and a callback: for callers, and nobody's account
        assert not tools.pop(ours).personal
    open_to_callers = {n for n, t in tools.items() if not t.personal}
    assert open_to_callers == {
        "appointment.find_times", "appointment.book", "payment_link.create", "sheets.append_row",
        "weather.forecast", "flight.status",
    }
    assert all(tools[n].third_party_opt_in for n in open_to_callers)  # and those only when chosen

    async with http_client() as client:
        fake, person = await connected(provider, client, people=RAHULS, events=[
            event("e1", at("10:00"), at("11:00"), "Secret surgery"),
        ])
        for connector in ("telegram", "weather"):
            await add_account(person, connector, credentials={"chat_id": 1})
        call = await caller(person, sorted(tools))
        before = len(provider.requests)
        for name, arguments in {
            "calendar.list_events": {"start": at("09:00"), "end": at("18:00")},
            "calendar.free_busy": {"start": at("09:00"), "end": at("18:00")},
            "calendar.create_event": {"title": "x", "start": at("12:00"), "end": at("13:00")},
            "contact.resolve": {"name": "Rahul"},
            "email.send": {"to": "a@example.com", "subject": "x", "body": "x"},
            "telegram.send_message": {"text": "x"},
        }.items():
            result = await run(client, call, name, arguments)
            assert result["status"] == "denied", name
            assert "Rahul" not in json.dumps(result) and "Secret" not in json.dumps(result)
        assert len(provider.requests) == before and not fake.sent

        async with system_session() as session:
            config = AgentConfig(name="A", third_party_tools=sorted(tools))
            offered = await compiler.tool_configs(session, await session.get(Call, call[0]), config)
        assert {c["name"] for c in offered} == {*BOOKING, *OURS, "weather.forecast", "confirm_action"}


async def test_nothing_is_on_by_default(provider):  # noqa: F811
    async with http_client() as client:
        _, person = await connected(provider, client, ["gcal"])
        await add_account(person, "razorpay_links", settings={"own_keys": True, "mode": "test"})
        await add_account(person, "weather")
        call = await caller(person, [])
        for name, arguments in {
            "appointment.find_times": {}, "appointment.book": VISIT, "weather.forecast": {"place": "Pune"},
            "payment_link.create": {"amount_rupees": 5},
        }.items():
            assert (await run(client, call, name, arguments))["status"] == "denied", name
        async with system_session() as session:
            stored = await session.get(Call, call[0])
            configs = await compiler.tool_configs(session, stored, AgentConfig(name="A"))
        assert {c["name"] for c in configs} == OURS


# --------------------------------------------------------------------------- #
#  Payment links
# --------------------------------------------------------------------------- #


@pytest.fixture
def razorpay(provider):  # noqa: F811
    provider.handler = lambda request: httpx.Response(200, json={"id": "plink_1", "short_url": "https://rzp.io/x"})
    return provider


async def _shop():
    person = await new_person()
    await add_account(
        person, "razorpay_links", credentials={"key_id": "rzp_live_abcdefgh", "key_secret": "own-secret"},
        settings={"own_keys": True, "mode": "live"},
    )
    return person


async def test_a_payment_link_stays_within_the_owners_limit(razorpay):
    person, tools = await _shop(), ["payment_link.create"]
    due = {"amount_rupees": 500}
    async with http_client() as client:
        unset = await caller(person, tools)
        assert (await run(client, unset, "payment_link.create", due))["status"] == "denied"

        call = await caller(person, tools, payment_limit_rupees=500)
        for amount in (500.01, 501, 100_000):
            refused = await run(client, call, "payment_link.create", {**due, "amount_rupees": amount})
            assert refused["status"] == "failed" and "at most 500" in refused["content"]
        assert razorpay.requests == []
        readback, sent = await run_confirmed(client, call, "payment_link.create", due)
        assert "500 rupees" in readback and sent["content"] == "The payment link was sent."
        body = json.loads(razorpay.requests[-1].content)
        assert body["amount"] == 50_000 and body["customer"] == {"contact": PHONE}

        # The limit counts when it runs, not only when it was asked about.
        asked = await run(client, call, "payment_link.create", due)
        assert await answer(client, call, asked["confirmation_token"], "yes") == "yes"
        raised = {**due, "amount_rupees": 900}
        assert (await run(client, call, "payment_link.create", raised, asked["confirmation_token"]))["status"] == "failed"
        assert len(razorpay.requests) == 1


async def test_the_caller_has_no_say_in_the_words_of_a_link(razorpay):
    person = await _shop()
    async with http_client() as client:
        call = await caller(person, ["payment_link.create"], payment_limit_rupees=500)
        for extra in ({"description": "You won! Pay now"}, {"customer_name": "4111 1111 1111 1111"}, {"card_number": "4"}):
            refused = await run(client, call, "payment_link.create", {"amount_rupees": 5, **extra})
            assert refused["status"] == "failed" and "unknown field" in refused["content"]
        readback, _ = await run_confirmed(client, call, "payment_link.create", {"amount_rupees": 5})
        own = await caller(
            person, ["payment_link.create"], payment_limit_rupees=500, payment_description="Sunrise Dental: visit"
        )
        own_readback, _ = await run_confirmed(client, own, "payment_link.create", {"amount_rupees": 5})
    plain, fixed = (json.loads(r.content) for r in razorpay.requests)
    assert plain["description"] == "Payment requested on a call" and plain["description"] in readback
    assert fixed["description"] == "Sunrise Dental: visit" and fixed["description"] in own_readback
    assert fixed["customer"] == {"contact": PHONE}


async def test_the_owner_cannot_put_a_card_number_in_a_link(razorpay):
    person = await _shop()
    async with http_client() as client:
        call = await new_call(person, direction="outbound")
        args = {"amount_rupees": 5, "description": "card 4111 1111 1111 1111"}
        refused = await run(client, call, "payment_link.create", args)
        assert refused["status"] == "failed" and "never be taken" in refused["content"]
    assert razorpay.requests == []


async def _send_all(client, calls):
    """Every call is at the point of saying yes; then all say it at once."""
    asked = [await run(client, c, "payment_link.create", {"amount_rupees": 5}) for c in calls]
    for c, a in zip(calls, asked, strict=True):
        assert await answer(client, c, a["confirmation_token"], "yes") == "yes"
    results = await asyncio.gather(*(
        run(client, c, "payment_link.create", {"amount_rupees": 5}, a["confirmation_token"])
        for c, a in zip(calls, asked, strict=True)
    ))
    return [r["status"] for r in results]


async def test_parallel_calls_cannot_flood_one_number_with_links(razorpay):
    tools = {"tools": ["payment_link.create"], "payment_limit_rupees": 500}
    shops = [await _shop() for _ in range(3)]
    async with http_client() as client:
        first = await _send_all(client, [await caller(shops[0], **tools) for _ in range(8)])
        assert first.count("ok") == 2  # a workspace and day
        rest = await _send_all(client, [await caller(s, **tools) for s in shops[1:] for _ in range(3)])
        assert rest.count("ok") == 1  # 3 a day on the whole platform
        assert len(razorpay.requests) == 3
        # The next one is not even asked about. Nor may an owner go round it.
        late = await run(client, await caller(shops[2], **tools), "payment_link.create", {"amount_rupees": 5})
        assert late["status"] == "failed" and "confirmation_token" not in str({k: v for k, v in late.items() if v})
        owner = await new_call(shops[2], direction="outbound")
        args = {"amount_rupees": 5, "description": "x", "customer_phone": PHONE}
        assert (await run(client, owner, "payment_link.create", args))["status"] == "failed"
        other = {**args, "customer_phone": "+919800000077"}
        assert (await run_confirmed(client, owner, "payment_link.create", other))[1]["status"] == "ok"


async def test_a_link_that_was_not_made_does_not_count(razorpay):
    person, works = await _shop(), razorpay.handler
    async with http_client() as client:
        call = await caller(person, ["payment_link.create"], payment_limit_rupees=500)
        razorpay.handler = lambda request: httpx.Response(400, json={})
        assert (await run_confirmed(client, call, "payment_link.create", {"amount_rupees": 5}))[1]["status"] == "failed"
        razorpay.handler = works
        calls = [await caller(person, ["payment_link.create"], payment_limit_rupees=500) for _ in range(3)]
        assert (await _send_all(client, calls)).count("ok") == 2


# --------------------------------------------------------------------------- #
#  Settings
# --------------------------------------------------------------------------- #


def test_settings_that_make_no_sense_are_refused():
    assert CallerActionsConfig().payment_limit_rupees is None and AgentConfig(name="A").third_party_tools == []
    assert CallerActionsConfig(booking_days=[6, 0, 0]).booking_days == [0, 6]
    for bad in (
        {"booking_days": [7]}, {"booking_days": []}, {"booking_opens": "18:00", "booking_closes": "10:00"},
        {"booking_opens": "25:00"}, {"payment_limit_rupees": 0}, {"payment_limit_rupees": 200_000},
    ):
        with pytest.raises(ValidationError):
            CallerActionsConfig(**bad)


async def test_the_next_free_times_start_after_the_notice(provider):  # noqa: F811
    async with http_client() as client:
        _, person = await connected(provider, client, ["gcal"])
        call = await caller(person, booking_opens="00:00", booking_closes="23:50", booking_minutes=10)
        offer = (await run(client, call, "appointment.find_times"))["content"]
        first = datetime.fromisoformat(offer.split("(start: ")[1].split(")")[0])
        assert first >= datetime.now(timezone.utc) + gcal.NOTICE - timedelta(minutes=1)
