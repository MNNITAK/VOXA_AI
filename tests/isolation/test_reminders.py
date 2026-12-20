"""P3: reminder and wake-up calls through the API (ARCHITECTURE §11.1 P3)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from control_plane.db.models import CallBrief, Task, UserPhone
from tests.db import system_session
from tests.isolation.registry import API, create_brief, phone

R = f"{API}/personal/reminders"
TOMORROW = datetime.now(UTC).replace(microsecond=0) + timedelta(days=1)


async def add_phone(client, *, verified: bool = True, primary: bool = True, label: str = "Mobile", **fields) -> str:
    async with system_session() as session:
        row = UserPhone(
            workspace_id=client.workspace_id, user_id=client.user_id, e164=phone(), label=label, code_attempts=0,
            is_primary=primary, verified_at=datetime.now(UTC) if verified else None, **fields,
        )
        session.add(row)
        await session.flush()
        return row.id


async def add(client, **body):
    return await client.post(R, json={"text": "Take the medicine", "run_at": TOMORROW.isoformat(), **body})


async def test_a_reminder_is_a_brief_to_the_users_own_phone(a, b):
    mine = await add_phone(a)
    made = await add(a)
    assert made.status_code == 201, made.text
    reminder = made.json()
    assert (reminder["kind"], reminder["text"], reminder["status"]) == ("reminder", "Take the medicine", "scheduled")
    assert (datetime.fromisoformat(reminder["run_at"]), reminder["phone_label"]) == (TOMORROW, "Mobile")
    async with system_session() as session:
        brief = await session.get(CallBrief, reminder["id"])
        own = await session.get(UserPhone, mine)
        assert (brief.target_phone, brief.requested_purpose) == (own.e164, "personal_self")
        assert (brief.next_attempt_at, brief.user_id, brief.created_by) == (TOMORROW, a.user_id, "user")

    assert [r["id"] for r in (await a.get(R)).json()] == [reminder["id"]]
    assert (await b.get(R)).json() == []
    assert (await a.delete(f"{R}/{reminder['id']}")).status_code == 204
    assert (await a.get(R)).json() == []
    assert [r["status"] for r in (await a.get(f"{R}?past=true")).json()] == ["cancelled"]


async def test_one_that_repeats_is_listed_once_with_its_next_time(a):
    await add_phone(a)
    made = (await add(a, kind="wakeup", text="", recurrence="FREQ=DAILY")).json()
    async with system_session() as session:  # as the scheduler does
        series = await session.get(CallBrief, made["id"])
        session.add(
            CallBrief(
                workspace_id=a.workspace_id, user_id=a.user_id, kind="wakeup", status="scheduled",
                target_phone=series.target_phone, spec=series.spec, run_at=TOMORROW, next_attempt_at=TOMORROW,
                parent_brief_id=series.id, idempotency_key=f"occ:{series.id}:{TOMORROW.isoformat()}",
            )
        )
        series.run_at = TOMORROW - timedelta(days=9)
    (listed,) = (await a.get(R)).json()
    assert (listed["kind"], listed["text"], listed["recurrence"]) == ("wakeup", "", "FREQ=DAILY")
    assert datetime.fromisoformat(listed["run_at"]) == TOMORROW
    assert (await a.delete(f"{R}/{made['id']}")).status_code == 204
    async with system_session() as session:
        statuses = select(CallBrief.status).where(CallBrief.workspace_id == a.workspace_id)
        assert set((await session.execute(statuses)).scalars()) == {"cancelled"}


@pytest.mark.parametrize("body,word", [
    ({"run_at": (TOMORROW - timedelta(days=2)).isoformat()}, "passed"),
    ({"text": " "}, "what to remind"),
    ({"recurrence": "FREQ=HOURLY"}, "daily"),
    ({"recurrence": "nonsense"}, "recurrence"),
])
async def test_what_cannot_be_kept_is_refused(a, body, word):
    await add_phone(a)
    refused = await add(a, **body)
    assert refused.status_code == 400 and word in refused.json()["detail"], refused.text
    assert (await a.get(R)).json() == []


async def test_only_a_verified_phone_is_rung(a):
    unproven = await add_phone(a, verified=False)
    claiming = await add_phone(a, verified=False, primary=False, pending_claim_until=TOMORROW)
    assert "no verified phone" in (await add(a)).json()["detail"]
    for phone_id in (unproven, claiming):
        assert (await add(a, phone_id=phone_id)).status_code == 400
    work = await add_phone(a, primary=False, label="Work")
    assert (await add(a)).json()["phone_label"] == "Work"
    home = await add_phone(a, label="Home")
    assert (await add(a)).json()["phone_label"] == "Home"
    assert (await add(a, phone_id=work)).json()["phone_label"] == "Work"
    assert home


async def test_another_users_phone_or_task_cannot_be_named(a, b):
    await add_phone(b)
    theirs = await add_phone(a)
    task = (await a.post(f"{API}/personal/tasks", json={"title": "x"})).json()["id"]
    assert (await add(b, phone_id=theirs)).status_code == 404
    assert (await add(b, task_id=task)).status_code == 404
    assert (await b.get(R)).json() == []
    made = await add(a, task_id=task)
    async with system_session() as session:
        assert (await session.get(Task, task)).remind_brief_id == made.json()["id"]


async def test_a_brief_of_another_kind_is_not_a_reminder(a):
    brief = await create_brief(a)
    assert (await a.delete(f"{R}/{brief}")).status_code == 404
    assert brief not in (await a.get(R)).text


async def test_daily_calls_are_ones_own_and_need_a_verified_phone(a, b):
    path = f"{API}/personal/daily-calls"
    off = (await a.get(path)).json()
    assert [off[name]["enabled"] for name in ("morning", "evening")] == [False, False]
    on = {**off, "morning": {"enabled": True, "at": "07:30", "skip_empty": True}}
    assert (await a.put(path, json=on)).status_code == 409
    await add_phone(a, verified=False)
    assert (await a.put(path, json=on)).status_code == 409
    mine = await add_phone(a)
    assert (await a.put(path, json=on)).status_code == 200
    assert (await a.get(path)).json()["morning"]["at"].startswith("07:30")
    assert (await b.get(path)).json() == off

    async def series():
        async with system_session() as session:
            query = select(CallBrief).where(CallBrief.workspace_id == a.workspace_id, CallBrief.is_series)
            return list((await session.execute(query)).scalars())

    async with system_session() as session:
        own = (await session.get(UserPhone, mine)).e164
    (brief,) = await series()
    assert (brief.target_phone, brief.requested_purpose, brief.status) == (own, "personal_self", "scheduled")
    assert (await a.delete(f"{API}/personal/phones/{mine}")).status_code == 204
    assert (await a.get(path)).json()["morning"]["enabled"] is False
    assert [b.status for b in await series()] == ["cancelled"]
