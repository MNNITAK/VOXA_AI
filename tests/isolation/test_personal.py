"""P1: notes, tasks, phones and the PIN, through the API (ARCHITECTURE §11.1 P1)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import jwt
import pytest
from sqlalchemy import select, update

from control_plane.db.models import Event, Job, PinAttempt, UserPhone
from control_plane.db.session import session_scope
from control_plane.personal.feature import FEATURE
from control_plane.tenancy import with_scope
from control_plane.verification import service as verification
from core.config.settings import get_settings
from tests.db import system_session
from tests.isolation.registry import API, phone

P = f"{API}/personal"
PIN, OTHER_PIN = "482913", "739164"


def scoped(client):
    return with_scope(client.workspace_id, user_id=client.user_id)


async def events_of(client, type_: str) -> list[dict]:
    async with system_session() as session:
        rows = await session.execute(
            select(Event).where(Event.workspace_id == client.workspace_id, Event.type == type_).order_by(Event.id)
        )
        return [e.payload for e in rows.scalars()]


# -- notes --------------------------------------------------------------------


async def test_three_points_are_kept_and_found_by_word(a, b):
    for body in ("Buy milk and 2 eggs", "Raju ka number 100% sahi hai", "दूध वाले को पैसे देने हैं"):
        made = await a.post(f"{P}/notes", json={"body": body, "tags": ["home"]})
        assert (made.status_code, made.json()["source"]) == (201, "dashboard"), made.text

    async def found(q, client=a):
        answer = await client.get(f"{P}/notes", params={"q": q})
        assert answer.status_code == 200, answer.text
        return [n["body"] for n in answer.json()["items"]]

    assert await found("MILK") == ["Buy milk and 2 eggs"]
    assert await found("what did I note about eggs?") == ["Buy milk and 2 eggs"]
    assert await found("दूध") == ["दूध वाले को पैसे देने हैं"]
    assert await found("100%") == ["Raju ka number 100% sahi hai"]
    assert (await found("raju milk eggs"))[0] == "Buy milk and 2 eggs"  # two words before one
    assert await found("%") == []
    assert await found("???") == []
    assert await found("milk", b) == []
    assert (await a.get(f"{P}/notes?tag=home")).json()["total"] == 3
    assert (await a.get(f"{P}/notes?tag=work")).json()["total"] == 0
    created = await events_of(a, "note.created")
    assert len(created) == 3 and "milk" not in str(created)


async def test_a_note_is_changed_and_deleted(a):
    note = (await a.post(f"{P}/notes", json={"title": "Shop", "body": "milk"})).json()
    url = f"{P}/notes/{note['id']}"
    changed = (await a.patch(url, json={"body": "curd", "tags": None})).json()
    assert (changed["title"], changed["body"], changed["tags"]) == ("Shop", "curd", [])
    assert (await a.patch(url, json={"title": None})).json()["title"] is None
    assert (await a.get(f"{P}/notes?q=curd")).json()["total"] == 1
    assert (await a.delete(url)).status_code == 204
    assert (await a.get(url)).status_code == 404
    assert (await a.post(f"{P}/notes", json={"body": "  "})).status_code == 422


async def test_the_number_of_notes_is_limited(a, monkeypatch):
    monkeypatch.setattr("control_plane.personal.notes.MAX_NOTES", 1)
    assert (await a.post(f"{P}/notes", json={"body": "x"})).status_code == 201
    full = await a.post(f"{P}/notes", json={"body": "y"})
    assert full.status_code == 409 and "Delete some" in full.json()["detail"]


# -- tasks --------------------------------------------------------------------


async def test_tasks_come_in_the_order_they_are_due(a):
    soon = datetime.now(UTC) + timedelta(hours=1)
    ids = {}
    for title, due in (("no date", None), ("later", soon + timedelta(days=1)), ("soon", soon)):
        body = {"title": title, "due_at": due.isoformat() if due else None}
        ids[title] = (await a.post(f"{P}/tasks", json=body)).json()["id"]

    async def titles(**params):
        return [t["title"] for t in (await a.get(f"{P}/tasks", params=params)).json()["items"]]

    assert await titles() == ["soon", "later", "no date"]
    for _ in range(2):
        done = (await a.patch(f"{P}/tasks/{ids['soon']}", json={"status": "done"})).json()
    assert done["completed_at"]
    assert len(await events_of(a, "task.completed")) == 1
    assert await titles() == ["later", "no date", "soon"]
    assert await titles(status="open") == ["later", "no date"]
    assert await titles(q="the DATE") == ["no date"]
    again = (await a.patch(f"{P}/tasks/{ids['soon']}", json={"status": "open"})).json()
    assert again["completed_at"] is None
    cleared = (await a.patch(f"{P}/tasks/{ids['later']}", json={"due_at": None, "title": None})).json()
    assert (cleared["title"], cleared["due_at"]) == ("later", None)
    assert (await a.delete(f"{P}/tasks/{ids['later']}")).status_code == 204
    assert (await a.post(f"{P}/tasks", json={"title": "x", "due_at": "2030-01-01T10:00:00"})).status_code == 422


async def test_a_task_made_by_a_call_back_is_listed_too(a):
    from control_plane.db.models import Task

    async with system_session() as session:
        session.add(Task(workspace_id=a.workspace_id, user_id=a.user_id, title="x", source="brief"))
    assert (await a.get(f"{P}/tasks")).json()["items"][0]["source"] == "brief"


# -- profile and PIN ----------------------------------------------------------


async def test_the_profile_is_checked(a):
    before = (await a.get(f"{P}/profile")).json()
    assert before["timezone"] and before["has_pin"] is False and before["personal_agent_id"]
    body = {"display_name": "Asha", "timezone": "Asia/Dubai", "language": "hi-IN", "require_pin_inbound": None}
    after = (await a.put(f"{P}/profile", json=body)).json()
    assert after == {**before, "display_name": "Asha", "timezone": "Asia/Dubai", "language": "hi-IN"}
    for bad in ({"timezone": "Mars/Base"}, {"language": "xx-YY"}):
        assert (await a.put(f"{P}/profile", json=bad)).status_code == 400


async def test_the_pin_is_set_changed_and_reset(a, monkeypatch):
    async def put(**body):
        return (await a.put(f"{P}/pin", json=body)).status_code

    assert await put(pin="111111") == 400
    assert await put(pin=PIN) == 204
    assert (await a.get(f"{P}/profile")).json()["has_pin"] is True
    assert await put(pin=OTHER_PIN) == 400  # the current one is missing
    assert await put(pin=OTHER_PIN, current_pin=OTHER_PIN) == 400
    assert await put(pin=OTHER_PIN, current_pin=PIN) == 204
    assert [await put(pin=PIN, current_pin=PIN) for _ in range(4)] == [400, 400, 429, 429]
    async with system_session() as session:  # each try is on record
        tries = select(PinAttempt).where(PinAttempt.user_id == a.user_id, PinAttempt.ok.is_(False))
        assert len((await session.execute(tries)).all()) == 4

    assert (await a.post(f"{P}/pin/reset")).status_code == 204
    assert (await a.get(f"{P}/profile")).json()["has_pin"] is False
    assert await put(pin=PIN) == 204
    assert await put(pin=OTHER_PIN, current_pin=PIN) == 204  # the lock is gone as well


@pytest.mark.parametrize("fva,recent", [([0, -1], True), ([10, 3], True), ([11, 0], False), ([-1, -1], False),
                                        (None, False), ("x", False)])
def test_a_reset_needs_a_recent_sign_in(monkeypatch, fva, recent):
    from control_plane.api import personal

    monkeypatch.setattr(type(get_settings()), "is_production", property(lambda _: True))
    token = jwt.encode({"sub": "u", **({"fva": fva} if fva is not None else {})}, "k" * 32, algorithm="HS256")
    assert personal._signed_in_recently(f"Bearer {token}") is recent
    assert personal._signed_in_recently(None) is False


# -- phones -------------------------------------------------------------------


@pytest.fixture
def calls_ready(monkeypatch):
    monkeypatch.setattr(verification, "CALLS_READY", True)


async def add(client, number: str) -> str:
    made = await client.post(f"{P}/phones", json={"phone": number, "label": "mobile"})
    assert made.status_code == 201, made.text
    assert made.json()["status"] == "unverified"
    return made.json()["id"]


async def speak(client, phone_id: str, code: str, *, at: datetime | None = None) -> None:
    """What the dialer does when it places the call."""
    with scoped(client):
        async with session_scope() as session:
            row = (await session.execute(select(UserPhone).where(UserPhone.id == phone_id))).scalar_one()
            await verification.expect_code(session, row, code, now=at or datetime.now(UTC))


async def confirm(client, phone_id: str, code: str):
    return await client.post(f"{P}/phones/{phone_id}/confirm", json={"code": code})


async def verified(client, number: str) -> str:
    phone_id = await add(client, number)
    await speak(client, phone_id, "135790")
    assert (await confirm(client, phone_id, "135790")).status_code == 200
    return phone_id


async def status_of(client, phone_id: str) -> str:
    return next(p["status"] for p in (await client.get(f"{P}/phones")).json() if p["id"] == phone_id)


async def test_a_number_is_added_once_and_only_an_indian_mobile(a):
    number = phone()
    await add(a, number[3:])  # as people write it
    assert (await a.get(f"{P}/phones")).json()[0]["e164"] == number
    assert (await a.post(f"{P}/phones", json={"phone": number})).status_code == 409
    for bad in ("+14155550100", "+91123", "+911234567890", "hello", "12"):
        assert (await a.post(f"{P}/phones", json={"phone": bad})).status_code == 400, bad


async def test_the_code_works_once_and_makes_the_first_phone_primary(a):
    first = await verified(a, phone())
    rows = (await a.get(f"{P}/phones")).json()
    assert (rows[0]["status"], rows[0]["is_primary"]) == ("verified", True)
    assert (await confirm(a, first, "135790")).status_code == 400
    second = await verified(a, phone())
    made = await a.patch(f"{P}/phones/{second}", json={"is_primary": True, "label": "work"})
    assert (made.json()["is_primary"], made.json()["label"]) == (True, "work")
    assert [p["is_primary"] for p in (await a.get(f"{P}/phones")).json()] == [False, True]
    assert (await a.delete(f"{P}/phones/{second}")).status_code == 204
    assert [p["is_primary"] for p in (await a.get(f"{P}/phones")).json()] == [True]
    third = await add(a, phone())
    assert (await a.patch(f"{P}/phones/{third}", json={"is_primary": True})).status_code == 409
    assert len(await events_of(a, "phone.verified")) == 2


async def test_five_wrong_codes_or_ten_minutes_end_a_code(a):
    phone_id = await add(a, phone())
    await speak(a, phone_id, "135790")
    texts = [(await confirm(a, phone_id, "000000")).json()["detail"] for _ in range(6)]
    assert ["not right" in t for t in texts] == [True] * 5 + [False]
    assert (await confirm(a, phone_id, "135790")).status_code == 400

    await speak(a, phone_id, "246801", at=datetime.now(UTC) - timedelta(minutes=10, seconds=1))
    assert "no longer valid" in (await confirm(a, phone_id, "246801")).json()["detail"]
    async with system_session() as session:
        row = (await session.execute(select(UserPhone).where(UserPhone.id == phone_id))).scalar_one()
        assert "246801" not in row.code_hash and row.verified_at is None


async def test_no_call_is_promised_before_there_can_be_one(a):
    refused = await a.post(f"{P}/phones/{await add(a, phone())}/verify")
    assert refused.status_code == 503 and "not switched on" in refused.json()["detail"]


async def test_verification_calls_are_limited_per_number_and_per_account(a, b, calls_ready):
    number = phone()
    mine, theirs = await add(a, number), await add(b, number)
    for client, phone_id in ((a, mine), (b, theirs)):
        asked = await client.post(f"{P}/phones/{phone_id}/verify")
        assert asked.status_code == 202, asked.text
        # A redacted call that no brief stands behind. Nothing here dials it.
        call = (await client.get(f"{API}/calls/{asked.json()['call_id']}")).json()
        assert call["status"] == "queued"
    assert (await b.post(f"{P}/phones/{theirs}/verify")).status_code == 429  # the third to this number
    other = await add(a, phone())
    codes = [(await a.post(f"{P}/phones/{other}/verify")).status_code for _ in range(3)]
    assert codes == [202, 202, 429]


async def contested(a, b) -> tuple[str, str]:
    number = phone()
    mine, theirs = await verified(a, number), await add(b, number)
    await speak(b, theirs, "975310")
    claim = (await confirm(b, theirs, "975310")).json()
    assert claim["status"] == "claiming" and claim["claim_until"]
    until = datetime.fromisoformat(claim["claim_until"])
    assert timedelta(hours=71) < until - datetime.now(UTC) <= timedelta(hours=72)
    assert await status_of(a, mine) == "contested"
    (told,) = await events_of(a, "phone.claim_requested")
    assert told["phone_id"] == mine and b.workspace_id not in str(told)
    return mine, theirs


async def test_a_claim_can_be_blocked(a, b):
    mine, theirs = await contested(a, b)
    assert (await a.post(f"{P}/phones/{mine}/block-claim")).json()["status"] == "verified"
    assert await status_of(b, theirs) == "unverified"
    for what in ("block-claim", "release"):
        assert (await a.post(f"{P}/phones/{mine}/{what}")).status_code == 409


async def test_a_claim_can_be_released_at_once(a, b):
    mine, theirs = await contested(a, b)
    assert (await a.post(f"{P}/phones/{mine}/release")).status_code == 204
    assert (await status_of(a, mine), await status_of(b, theirs)) == ("unverified", "verified")


async def test_deleting_a_contested_number_gives_it_away(a, b):
    mine, theirs = await contested(a, b)
    assert (await a.delete(f"{P}/phones/{mine}")).status_code == 204
    assert await status_of(b, theirs) == "verified"


async def test_an_unanswered_claim_succeeds_after_72_hours(a, b):
    mine, theirs = await contested(a, b)
    async with system_session() as session:
        job = (
            await session.execute(
                select(Job).where(Job.workspace_id == b.workspace_id, Job.kind == verification.CLAIM_JOB)
            )
        ).scalar_one()
    assert job.run_at > datetime.now(UTC) + timedelta(hours=71)

    await FEATURE.jobs[verification.CLAIM_JOB](None)
    assert await status_of(a, mine) == "contested"  # too early
    async with system_session() as session:
        await session.execute(
            update(UserPhone).where(UserPhone.id == theirs)
            .values(pending_claim_until=datetime.now(UTC) - timedelta(seconds=1))
        )
        await session.execute(
            update(UserPhone).where(UserPhone.id == mine).values(verified_at=datetime.now(UTC) - timedelta(days=9))
        )
    await FEATURE.jobs[verification.CLAIM_JOB](None)
    await FEATURE.jobs[verification.CLAIM_JOB](None)
    assert (await status_of(a, mine), await status_of(b, theirs)) == ("unverified", "verified")


async def test_without_a_person_there_is_no_assistant(a):
    from control_plane.crypto import hash_api_key
    from control_plane.db.models import Workspace

    async with system_session() as session:
        (await session.get(Workspace, a.workspace_id)).api_key_hash = hash_api_key("key-of-a")
    del a.headers["Authorization"]
    assert (await a.get(f"{P}/notes", headers={"X-API-Key": "key-of-a"})).status_code == 403
