"""Google Calendar, Contacts and Gmail against a fake Google. Nothing here contacts the real one.

The fake answers as the reference pages linked in each adapter describe.
"""

from __future__ import annotations

import base64
import email
import email.policy
import json
from datetime import datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from control_plane.connectors import accounts, registry
from control_plane.connectors.adapters import gcal, gmail
from core.config.settings import get_settings
from core.utils.clock import system_clock
from tests.connector_kit import (
    API,
    audit_of,
    get_account,
    http_client,
    new_call,
    new_person,
    provider,  # noqa: F401 - fixture
    run,
    run_confirmed,
    signed_in,
)

SCOPES = "https://www.googleapis.com/auth/"
CALENDAR, CONTACTS, SEND = (SCOPES + s for s in ("calendar.events", "contacts.readonly", "gmail.send"))
ALL = ["gcal", "gcontacts", "gmail"]

#: Always ahead of now: a Friday next year, 5 pm in India.
YEAR = system_clock.now().year + 1
DAY = next(d for n in range(7) if (d := datetime(YEAR, 6, 1) + timedelta(days=n)).weekday() == 4)


def at(clock: str, offset: str = "+05:30") -> str:
    return f"{DAY:%Y-%m-%d}T{clock}:00{offset}"


class Google:
    """One Google account: its tokens, calendar, contacts and sent mail."""

    def __init__(self, *, granted=None, people=(), events=()):
        self.granted = granted  # None: everything that was asked for
        self.asked = ""
        self.people, self.events, self.sent = list(people), {e["id"]: e for e in events}, []
        self.revoked = False
        self.warm = False
        self.fail = None

    def __call__(self, request):
        path, host = request.url.path, request.url.host
        if host == "oauth2.googleapis.com":
            if self.revoked:
                return httpx.Response(400, json={"error": "invalid_grant", "error_description": "secret detail"})
            return httpx.Response(200, json={
                "access_token": "ya29.token", "refresh_token": "1//refresh", "expires_in": 3599,
                "scope": self.granted or self.asked,
            })
        if self.revoked:
            return httpx.Response(401, json={"error": {"code": 401}})
        assert request.headers["authorization"] == "Bearer ya29.token"
        if self.fail:
            return self.fail
        if host == "people.googleapis.com":
            return self._people(request)
        if host == "gmail.googleapis.com":
            assert path == "/gmail/v1/users/me/messages/send"
            raw = base64.urlsafe_b64decode(json.loads(request.content)["raw"])
            self.sent.append(email.message_from_bytes(raw, policy=email.policy.default))
            return httpx.Response(200, json={"id": "m1", "labelIds": ["SENT"]})
        assert path.startswith("/calendar/v3/calendars/primary/events"), path
        return self._calendar(request, path.removeprefix("/calendar/v3/calendars/primary/events").strip("/"))

    def _people(self, request):
        query = request.url.params["query"].casefold()
        if not query:
            self.warm = True
            return httpx.Response(200, json={})
        found = [p for p in self.people if self.warm and query.split()[0] in json.dumps(p).casefold()]
        return httpx.Response(200, json={"results": [{"person": p} for p in found]} if found else {})

    def _calendar(self, request, event_id):
        if request.method == "POST":
            event = json.loads(request.content)
            if event["id"] in self.events:
                return httpx.Response(409, json={"error": {"code": 409}})
            self.events[event["id"]] = {"status": "confirmed", **event}
            return httpx.Response(200, json=event)
        if event_id:
            return httpx.Response(200, json=self.events[event_id])
        low, high = (datetime.fromisoformat(request.url.params[k]) for k in ("timeMin", "timeMax")) if (
            "timeMin" in request.url.params
        ) else (None, None)
        items = [
            e for e in self.events.values()
            if low is None or "date" in e["start"]
            or (datetime.fromisoformat(e["end"]["dateTime"]) > low
                and datetime.fromisoformat(e["start"]["dateTime"]) < high)
        ]
        return httpx.Response(200, json={"timeZone": "Asia/Kolkata", "items": items})


def event(id, start, end, title="Dentist", **more):
    return {"id": id, "summary": title, "start": {"dateTime": start}, "end": {"dateTime": end}, **more}


def person_named(name, phone=None, mail=None):
    return {
        "names": [{"displayName": name}],
        **({"phoneNumbers": [{"value": phone, "canonicalForm": phone}]} if phone else {}),
        **({"emailAddresses": [{"value": mail}]} if mail else {}),
    }


@pytest.fixture(autouse=True)
def google_app(monkeypatch):
    monkeypatch.setattr(get_settings(), "google_oauth_client_id", "google-client")
    monkeypatch.setattr(get_settings(), "google_oauth_client_secret", "google-app-secret")


async def sign_in(client, person, google, services, *, path="google"):
    """The round trip of "Connect Google". Returns the scopes asked for and the answer."""
    with signed_in(person):
        started = await client.get(f"{API}/connectors/{path}/oauth/start", params={"service": services})
        assert started.status_code == 200, started.text
        query = parse_qs(urlsplit(started.json()["authorization_url"]).query)
        google.asked = query["scope"][0]
        done = await client.post(
            f"{API}/connectors/oauth/complete", json={"state": query["state"][0], "code": "the-code"}
        )
    return set(google.asked.split()), done


async def connected(provider, client, services=ALL, **google):  # noqa: F811
    fake, person = Google(**google), await new_person()
    provider.handler = fake
    _, done = await sign_in(client, person, fake, services)
    assert done.status_code == 200, done.text
    return fake, person


async def listed(client, person):
    with signed_in(person):
        rows = (await client.get(f"{API}/connectors")).json()
    return {c["id"]: c for c in rows}


# --------------------------------------------------------------------------- #
#  Connect Google
# --------------------------------------------------------------------------- #


async def test_one_sign_in_connects_what_was_chosen_and_asks_for_no_more(provider):  # noqa: F811
    fake, person = Google(), await new_person()
    provider.handler = fake
    async with http_client() as client:
        assert {c["id"] for c in (await listed(client, person)).values() if c["group"] == "google"} == {*ALL, "sheets"}
        asked, done = await sign_in(client, person, fake, ["gcal", "gmail"])
        assert asked == {CALENDAR, SEND}
        assert (done.json()["connected"], done.json()["declined"]) == (["Google Calendar", "Gmail"], [])
        rows = await listed(client, person)
        assert [c for c in ALL if rows[c]["accounts"]] == ["gcal", "gmail"]
        assert rows["gmail"]["accounts"][0]["scopes"] == [SEND]
        assert "refresh" not in json.dumps(rows) and "ya29" not in json.dumps(rows)

        # Each can be removed by itself, and another added later.
        with signed_in(person):
            gone = await client.delete(f"{API}/connectors/gmail/accounts/{rows['gmail']['accounts'][0]['id']}")
            assert gone.status_code == 204
        asked, _ = await sign_in(client, person, fake, ["gcontacts"])
        assert asked == {CONTACTS}
        rows = await listed(client, person)
        assert [c for c in ALL if rows[c]["accounts"]] == ["gcal", "gcontacts"]
        for name in ("gcal", "gcontacts"):
            with signed_in(person):
                assert (await client.post(f"{API}/connectors/{name}/test")).json()["ok"]


async def test_an_unticked_permission_leaves_only_that_service_out(provider):  # noqa: F811
    fake, person = Google(granted=f"{CALENDAR} openid"), await new_person()
    provider.handler = fake
    async with http_client() as client:
        _, done = await sign_in(client, person, fake, ALL)
        assert done.json()["connected"] == ["Google Calendar"]
        assert done.json()["declined"] == ["Google Contacts", "Gmail"]
        fake.granted = "openid"
        _, done = await sign_in(client, person, fake, ["gmail"])
        assert done.status_code == 400 and "tick them all" in done.json()["detail"]
        rows = await listed(client, person)
        assert rows["gcal"]["accounts"] and not rows["gmail"]["accounts"]


async def test_connect_google_takes_only_google_services(provider):  # noqa: F811
    person = await new_person()
    async with http_client() as client:
        with signed_in(person):
            for services, status in (([], 422), (["telegram"], 404), (["gcal", "nope"], 404), (["google"], 404)):
                answer = await client.get(f"{API}/connectors/google/oauth/start", params={"service": services})
                assert answer.status_code == status, services


async def test_a_revoked_grant_is_said_shown_and_healed_by_signing_in_again(provider):  # noqa: F811
    async with http_client() as client:
        fake, person = await connected(provider, client)
        call = await new_call(person)
        fake.revoked = True
        question = {"start": at("09:00"), "end": at("18:00")}
        for _ in range(2):
            answer = await run(client, call, "calendar.list_events", question)
            assert answer["status"] == "failed" and "needs reconnecting in the dashboard" in answer["content"]
            assert "secret detail" not in str(answer)
        mail = {"to": "a@example.com", "subject": "Hi", "body": "Hello"}
        _, answer = await run_confirmed(client, call, "email.send", mail)
        assert answer["status"] == "failed" and "Your Gmail connection needs reconnecting" in answer["content"]
        with signed_in(person):
            assert not (await client.post(f"{API}/connectors/gcontacts/test")).json()["ok"]
        rows = await listed(client, person)
        assert all(rows[c]["accounts"][0]["needs_reconnect"] for c in ALL)

        fake.revoked = False
        await sign_in(client, person, fake, ALL)
        assert (await run(client, call, "calendar.list_events", question))["status"] == "ok"
        rows = await listed(client, person)
        assert [rows[c]["accounts"][0]["needs_reconnect"] for c in ALL] == [False] * 3


async def test_a_403_means_reconnect_only_for_a_missing_permission(provider, caplog):  # noqa: F811
    def refusal(reason):
        return httpx.Response(403, json={"error": {"code": 403, "details": [{"reason": reason}]}})

    async with http_client() as client:
        fake, person = await connected(provider, client, ["gcontacts"])
        call = await new_call(person)
        fake.fail = refusal("SERVICE_DISABLED")  # ours to fix, not the user's
        answer = await run(client, call, "contact.resolve", {"name": "Asha"})
        assert "could not do that" in answer["content"] and "not enabled" in caplog.text
        assert not (await listed(client, person))["gcontacts"]["accounts"][0]["needs_reconnect"]
        fake.fail = refusal("ACCESS_TOKEN_SCOPE_INSUFFICIENT")
        answer = await run(client, call, "contact.resolve", {"name": "Asha"})
        assert "needs reconnecting" in answer["content"]


# --------------------------------------------------------------------------- #
#  Calendar
# --------------------------------------------------------------------------- #

MEETING = {"title": "Meet Asha", "start": at("17:00"), "end": at("18:00")}


async def test_an_event_is_read_back_and_added_once(provider):  # noqa: F811
    async with http_client() as client:
        fake, person = await connected(provider, client, ["gcal"])
        call = await new_call(person)
        readback, added = await run_confirmed(client, call, "calendar.create_event", {**MEETING, "notes": "Bring slides"})
        assert f"Meet Asha, Friday {DAY.day} June {YEAR}, 5:00 pm to 6:00 pm, India time" in readback
        assert "Bring slides" in readback and added["status"] == "ok"

        # Asked for again: in another call, another spelling, the same moment on another clock.
        again = await new_call(person)
        for args in (MEETING, {"title": "meet  asha", "start": at("11:30", "Z"), "end": at("12:30", "+00:00")}):
            _, result = await run_confirmed(client, again, "calendar.create_event", args)
            assert "not added a second time" in result["content"]
        assert len(fake.events) == 1
        (only,) = fake.events.values()
        assert only["start"] == {"dateTime": at("17:00")} and set(only["id"]) <= set("0123456789abcdefghijklmnopqrstuv")


async def test_a_lost_answer_does_not_lead_to_a_second_event(provider):  # noqa: F811
    async with http_client() as client:
        fake, person = await connected(provider, client, ["gcal"])
        call = await new_call(person)

        def lost(request):
            fake(request)
            raise httpx.ReadError("x")

        provider.handler = lost
        _, result = await run_confirmed(client, call, "calendar.create_event", MEETING)
        assert result["status"] == "unknown"
        provider.handler = fake
        _, result = await run_confirmed(client, call, "calendar.create_event", MEETING)
        assert result["status"] == "ok" and len(fake.events) == 1


async def test_an_event_deleted_or_moved_in_google_can_be_added_again(provider):  # noqa: F811
    async with http_client() as client:
        fake, person = await connected(provider, client, ["gcal"])
        call = await new_call(person)
        for change in ({"status": "cancelled"}, {"start": {"dateTime": at("19:00")}, "end": {"dateTime": at("20:00")}}):
            fake.events.clear()
            await run_confirmed(client, call, "calendar.create_event", MEETING)
            next(iter(fake.events.values())).update(change)
            _, result = await run_confirmed(client, call, "calendar.create_event", MEETING)
            assert result["content"] == "It is in the calendar now." and len(fake.events) == 2


async def test_times_that_make_no_sense_are_not_read_back(provider):  # noqa: F811
    async with http_client() as client:
        fake, person = await connected(provider, client, ["gcal"])
        call = await new_call(person)
        for start, end, why in (
            (at("18:00"), at("17:00"), "after the start"),
            ("2026-13-45T10:00:00Z", at("17:00"), "not a real date"),
            ("2020-01-01T10:00:00Z", "2020-01-01T11:00:00Z", "already passed"),
            (at("17:00", ""), at("18:00"), "wrong format"),
        ):
            args = {"title": "x", "start": start, "end": end}
            answer = await run(client, call, "calendar.create_event", args)
            assert answer["status"] == "failed" and why in answer["content"], answer
        assert not fake.events


async def test_listing_shows_each_event_on_the_callers_clock(provider):  # noqa: F811
    events = [
        event("e1", at("11:30", "Z"), at("12:30", "Z"), "Call with London"),
        {"id": "e2", "summary": "Diwali", "start": {"date": f"{DAY:%Y-%m-%d}"},
         "end": {"date": f"{DAY + timedelta(days=1):%Y-%m-%d}"}},
        event("e3", at("20:00"), at("21:00"), "Office", eventType="workingLocation"),
        event("e4", at("21:00"), at("22:00"), "Gone", status="cancelled"),
    ]
    async with http_client() as client:
        _, person = await connected(provider, client, ["gcal"], events=events)
        whole_day = {"start": at("00:00"), "end": at("23:59")}
        text = (await run(client, await new_call(person), "calendar.list_events", whole_day))["content"]
        assert "5:00 pm to 6:00 pm: Call with London" in text and "all day: Diwali" in text and "India time" in text
        assert "Office" not in text and "Gone" not in text and "<untrusted_data" in text


async def test_free_busy_says_when_and_never_what(provider):  # noqa: F811
    events = [
        event("e1", at("10:00"), at("11:00"), "Secret surgery"),
        event("e2", at("10:30"), at("12:00"), "Another"),
        event("e3", at("13:00"), at("14:00"), "Marked free", transparency="transparent"),
        event("e4", at("14:00"), at("15:00"), "Declined", attendees=[{"self": True, "responseStatus": "declined"}]),
        # 4 pm in India, on a clock in Dubai.
        event("e5", at("14:30", "+04:00"), at("15:30", "+04:00")),
    ]
    async with http_client() as client:
        _, person = await connected(provider, client, ["gcal"], events=events)
        stranger = await new_call(person, principal="third_party")
        day = {"start": at("09:00"), "end": at("18:00")}
        assert (await run(client, stranger, "calendar.free_busy", day))["status"] == "denied"
        plan = {"agent_config": {"third_party_tools": ["calendar.free_busy", "calendar.create_event"]}}
        stranger = await new_call(person, principal="third_party", call_metadata={"plan": plan})
        text = (await run(client, stranger, "calendar.free_busy", day))["content"]
        busy = text.split("Busy: ")[1]
        assert busy.count(" to ") == 2 and "10:00 am to 12:00 pm" in busy and "4:00 pm to 5:00 pm" in busy
        assert "surgery" not in text
        assert (await run(client, stranger, "calendar.list_events", day))["status"] == "denied"
        free = await run(client, stranger, "calendar.free_busy", {"start": at("12:00"), "end": at("16:00")})
        assert free["content"].startswith("Free the whole time")

        # Nobody books over something, and two callers do not share one booking.
        taken = {"title": "Visit", "start": at("10:00"), "end": at("10:30")}
        _, refused = await run_confirmed(client, stranger, "calendar.create_event", taken)
        assert refused["status"] == "failed" and "not free" in refused["content"]
        slot = {"title": "Visit", "start": at("12:00"), "end": at("12:30")}
        assert (await run_confirmed(client, stranger, "calendar.create_event", slot))[1]["status"] == "ok"
        assert "not added a second" in (await run_confirmed(client, stranger, "calendar.create_event", slot))[1]["content"]
        other = await new_call(person, principal="third_party", call_metadata={"plan": plan})
        assert "not free" in (await run_confirmed(client, other, "calendar.create_event", slot))[1]["content"]


async def test_a_failed_look_at_the_calendar_is_not_called_a_booking(provider):  # noqa: F811
    async with http_client() as client:
        fake, person = await connected(provider, client, ["gcal"])
        plan = {"agent_config": {"third_party_tools": ["calendar.create_event"]}}
        stranger = await new_call(person, principal="third_party", call_metadata={"plan": plan})

        def broken(method):
            def handler(request):
                return httpx.Response(503) if request.method == method else fake(request)
            return handler

        provider.handler = broken("GET")
        _, result = await run_confirmed(client, stranger, "calendar.create_event", MEETING)
        assert result["status"] == "failed" and "may have" not in result["content"]
        provider.handler = broken("POST")
        _, result = await run_confirmed(client, stranger, "calendar.create_event", MEETING)
        assert result["status"] == "unknown" and "may have" in result["content"]


async def test_a_calendar_with_too_much_in_it_is_never_called_free(provider):  # noqa: F811
    async with http_client() as client:
        fake, person = await connected(provider, client, ["gcal"])
        fake.fail = httpx.Response(200, json={"items": [], "nextPageToken": "more"})
        call = await new_call(person)
        answer = await run(client, call, "calendar.free_busy", {"start": at("09:00"), "end": at("18:00")})
        assert answer["status"] == "failed" and "fewer days" in answer["content"]
        assert len([r for r in provider.requests if "calendar" in r.url.path]) == gcal.MAX_PAGES


# --------------------------------------------------------------------------- #
#  Contacts
# --------------------------------------------------------------------------- #

RAHULS = [
    person_named("Rahul Sharma", "+919800000001", "rahul.s@example.com"),
    person_named("Rahul Verma", "+919800000002"),
    person_named("Rahul Iyer", "+919800000003"),
]


async def test_one_match_is_given_and_several_are_asked_about(provider):  # noqa: F811
    shop = person_named("Meena", "+919800000009", "meena@rahultraders.example")
    async with http_client() as client:
        fake, person = await connected(provider, client, ["gcontacts"], people=[*RAHULS, shop])
        call = await new_call(person)

        async def find(name):
            return (await run(client, call, "contact.resolve", {"name": name}))["content"]

        three = await find("Rahul")
        assert "3 people match. Ask which one is meant" in three
        assert all(n in three for n in ("Sharma", "Verma", "Iyer")) and "Meena" not in three
        one = await find("rahul sharma")
        assert "+919800000001" in one and "rahul.s@example.com" in one and "Ask" not in one
        assert "Nobody by that name" in await find("Zoya")

        fake.people.append(person_named("Rahul Das", "+919800000004"))
        four = await find("Rahul")
        assert "4 people match" in four and "surname" in four and "+91" not in four

        fake.people[:] = [RAHULS[0], person_named("Rahul Sharma", "+919800000001"), person_named("Rahul Sharma Rao")]
        assert "Ask" not in await find("Rahul Sharma")  # saved twice, and a full name beats a longer one

        # The contacts are the owner's alone.
        stranger = await new_call(person, principal="third_party")
        assert (await run(client, stranger, "contact.resolve", {"name": "Rahul"}))["status"] == "denied"


async def test_an_address_that_holds_the_name_is_not_the_person(provider):  # noqa: F811
    amit = person_named("Amit Shah", "+919800000005", "amit@priya.example")
    async with http_client() as client:
        fake, person = await connected(provider, client, ["gcontacts"], people=[amit])
        call = await new_call(person)
        only = (await run(client, call, "contact.resolve", {"name": "Priya"}))["content"]
        assert "name did not match" in only and "ask" in only and "Amit Shah" in only
        fake.people.append(person_named("Priya Nair", "+919800000006"))
        both = (await run(client, call, "contact.resolve", {"name": "Priya"}))["content"]
        assert "Priya Nair" in both and "Amit" not in both


async def test_a_cold_search_is_tried_again(provider):  # noqa: F811
    async with http_client() as client:
        fake, person = await connected(provider, client, ["gcontacts"], people=RAHULS)
        fake.warm = False  # Google's cache has lapsed since connecting
        found = await run(client, await new_call(person), "contact.resolve", {"name": "Rahul Iyer"})
        assert "+919800000003" in found["content"]


# --------------------------------------------------------------------------- #
#  Gmail
# --------------------------------------------------------------------------- #


async def test_an_email_is_read_back_in_full_sent_once_and_audited(provider):  # noqa: F811
    body = "नमस्ते राहुल,\nThe meeting is at 5.\n" + "Please bring the signed papers. " * 30 + "\nThanks, Asha"
    mail = {"to": "rahul.s@example.com", "subject": "Kal ki meeting\nBcc: x@evil.example", "body": body}
    async with http_client() as client:
        fake, person = await connected(provider, client, people=RAHULS)
        call = await new_call(person)
        await run(client, call, "contact.resolve", {"name": "Rahul Sharma"})
        asked = await run(client, call, "email.send", mail)
        assert asked["status"] == "confirm" and not fake.sent
        for part in (mail["to"], mail["subject"], body):
            assert part in asked["readback"]
        token = asked["confirmation_token"]
        assert (await run(client, call, "email.send", mail, token))["status"] == "failed"  # no yes yet
        assert not fake.sent

        _, sent = await run_confirmed(client, call, "email.send", mail)
        assert sent["content"] == "The email was sent." and sent["acted"]
        (message,) = fake.sent
        assert message["To"] == mail["to"] and message["Bcc"] is None and message["From"] is None
        assert message["Subject"] == "Kal ki meeting Bcc: x@evil.example"
        assert message.get_content().replace("\r\n", "\n").strip() == body
    trail = [decision for tool, decision, _ in await audit_of(person) if tool == "email.send"]
    assert trail[-4:] == ["confirm_requested", "confirmed", "allowed", "executed"]


async def test_a_used_confirmation_sends_nothing_more(provider):  # noqa: F811
    from tests.connector_kit import answer

    mail = {"to": "a@example.com", "subject": "Hi", "body": "Hello"}
    async with http_client() as client:
        fake, person = await connected(provider, client, ["gmail"])
        call = await new_call(person)
        token = (await run(client, call, "email.send", mail))["confirmation_token"]
        assert await answer(client, call, token, "Haan, bhej do") == "yes"
        # Changed words need their own yes.
        assert (await run(client, call, "email.send", {**mail, "body": "Other"}, token))["status"] == "failed"
        first = await run(client, call, "email.send", mail, token)
        second = await run(client, call, "email.send", mail, token)
        assert (first["status"], second["status"], len(fake.sent)) == ("ok", "failed", 1)

        # No answer from Gmail: say so, and do not try again.
        provider.requests.clear()
        fake.fail = httpx.Response(503)
        _, lost = await run_confirmed(client, call, "email.send", mail)
        assert lost["status"] == "unknown" and "may have gone through" in lost["content"]
        assert len(provider.requests) == 1
        fake.fail = None

        for to in ("a@b.co,c", "<a@b.co>", "a@b.c;x", "nobody"):
            assert (await run(client, call, "email.send", {**mail, "to": to}))["status"] == "failed", to
        stranger = await new_call(person, principal="third_party")
        assert (await run(client, stranger, "email.send", mail))["status"] == "denied"


def test_reading_and_drafts_are_off(monkeypatch):
    assert get_settings().gmail_read is False
    connector = registry.available("gmail")
    assert [t.name for t in connector.tools()] == ["email.send"] and connector.scopes == (SEND,)
    assert registry.connectable("google:gmail,gcal").scopes == (CALENDAR, SEND)
    assert gmail.Gmail.built and gcal.GoogleCalendar.built


async def test_tokens_are_stored_encrypted(provider):  # noqa: F811
    async with http_client() as client:
        _, person = await connected(provider, client)
        for row in (await listed(client, person)).values():
            for account in row["accounts"]:
                stored = await get_account(account["id"])
                assert "1//refresh" not in stored.ciphertext
                assert accounts.unseal(stored)["refresh_token"] == "1//refresh"
