"""The outbox: emitted with its change, dispatched once, only to its own workspace (§8)."""

from __future__ import annotations

import asyncio
import os
import re
import uuid
from datetime import datetime, timedelta, timezone

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest  # noqa: E402
from sqlalchemy import select  # noqa: E402

from control_plane.db.models import Event, Job, WebhookDelivery, WebhookReceipt  # noqa: E402
from control_plane.db.session import session_scope  # noqa: E402
from control_plane.events import dispatcher  # noqa: E402
from control_plane.events.dispatcher import HandlerJob, dispatch_once  # noqa: E402
from control_plane.events.outbox import REDACTED, emit, scrub  # noqa: E402
from control_plane.events.receipts import first_time  # noqa: E402
from control_plane.events.types import SUBSCRIBABLE, EventType, matches  # noqa: E402
from control_plane.jobs import enqueue, queue  # noqa: E402
from control_plane.tenancy import ScopeMissing, system_scope  # noqa: E402
from core.utils.clock import FakeClock  # noqa: E402
from tests.db import system_session  # noqa: E402
from tests.events import make_tenant, quiet  # noqa: E402, F401

pytestmark = pytest.mark.usefixtures("quiet")
T0 = datetime(2026, 1, 5, 9, 0, tzinfo=timezone.utc)


# -- emit ----------------------------------------------------------------------


async def test_an_event_is_rolled_back_with_its_change():
    a = await make_tenant()
    with pytest.raises(RuntimeError), a.scope():
        async with session_scope() as session:
            await emit(session, EventType.TASK_CREATED)
            raise RuntimeError
    assert await a.rows(Event) == []


async def test_scope_decides_whose_event_it_is():
    a = await make_tenant()
    event = await a.emit(EventType.TASK_CREATED, subject_type="task", subject_id="t1", payload={"n": 1})
    assert (event.workspace_id, event.type, event.payload) == (a.workspace_id, "task.created", {"n": 1})
    with pytest.raises(ScopeMissing):  # a tenant cannot raise a platform alarm
        await a.emit(EventType.SYSTEM_JOB_DEAD)
    with pytest.raises(ScopeMissing), system_scope("test"):  # and the platform must say whose it is
        async with session_scope() as session:
            await emit(session, EventType.TASK_CREATED)


@pytest.mark.parametrize(
    "payload",
    [
        {"pin": "482913"}, {"user": {"pin_hash": "$argon2id$v=19$x"}}, {"digits": "482913"}, {"otp": 482913},
        {"api_key": "x1"}, {"apiKey": "x1"}, {"access_token": "x1"}, {"Authorization": "x1"},
        {"list": [{"password": "x1"}]}, {"callToken": "x1"}, {"client-secret": "x1"},
    ],
)
async def test_secrets_by_name_never_reach_an_event(payload, caplog):
    a = await make_tenant()
    await a.emit(EventType.CALL_ENDED, payload={"ok": "kept", **payload})
    (event,) = await a.rows(Event)
    assert event.payload["ok"] == "kept" and REDACTED in str(event.payload)
    ours = "".join(r.getMessage() for r in caplog.records if r.name == "control_plane.events.outbox")
    assert "a secret was taken out" in ours
    for value in ("482913", "x1", "argon2id"):
        assert value not in str(event.payload) and value not in ours


@pytest.mark.parametrize(
    "text",
    [
        "my PIN is 482913", "otp: 4821", "Bearer abcdefgh12345678", "key " + "sk" + "-abcdefghijklmnop1234",
        "gsk" + "_abcdefghijklmnop1234", "whsec" + "_abcdefghijklmnop1234", "rzp_test" + "_abcdefghijklmnop",
        "123456789:" + "A" * 35, "eyJhbGciOiJI" + ".eyJzdWIiOiIx.c2lnbmF0dXJl",
        "-----BEGIN " + "PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----",
    ],
)
def test_secrets_by_shape_are_taken_out_of_text(text):
    clean = scrub({"summary": f"He said {text}."})["summary"]
    assert REDACTED in clean and clean.startswith("He said ")
    assert not re.search(r"\d{4}|abcdef|AAAA|eyJ|BEGIN", clean)


def test_ordinary_values_are_left_alone():
    payload = {
        "phone_number": "+919800000001", "payment_link_id": "plink_ABC123", "pin_code": "560001",
        "summary": "Deliver to pin code 560001, order 48213.", "retry_at": "2026-01-05T09:00:00+00:00",
        "all_callers": False, "amount_paise": 150000, "connector_id": "google_tasks", "n": None,
    }
    assert scrub(payload) == payload


async def test_values_postgres_refuses_do_not_stop_the_change():
    a = await make_tenant()
    await a.emit(EventType.CALL_ENDED, payload={"x": float("nan"), "y": "a\x00b"})
    assert (await a.rows(Event))[0].payload == {"x": None, "y": "ab"}


# -- dispatch -------------------------------------------------------------------


def consumer(event: Event):
    yield HandlerJob("test", "test.events", {"type": event.type})


async def jobs_of(tenant) -> list[Job]:
    return [job for job in await tenant.rows(Job) if job.kind == "test.events"]


async def test_an_event_reaches_only_its_own_workspaces_webhooks():
    a, b = await make_tenant(), await make_tenant()
    for tenant in (a, b):
        await tenant.webhook("*")
    event = await a.emit(EventType.CALL_ENDED, payload={"call_id": "c"})
    assert await dispatch_once([consumer]) == 1
    (delivery,) = await a.rows(WebhookDelivery)
    assert (delivery.event_id, delivery.status) == (event.id, "pending")
    assert await b.rows(WebhookDelivery) == []
    (job,) = await jobs_of(a)
    assert job.idempotency_key == f"{a.workspace_id}:test:{event.event_uid}"
    assert await jobs_of(b) == []


async def test_parallel_dispatchers_never_fan_out_twice():
    a = await make_tenant()
    await a.webhook("task.*")
    for _ in range(30):
        await a.emit(EventType.TASK_CREATED)
    await asyncio.gather(*(dispatch_once([consumer], limit=10) for _ in range(6)))
    while await dispatch_once([consumer]):
        pass
    assert len(await a.rows(WebhookDelivery)) == len(await jobs_of(a)) == 30


async def test_a_dispatcher_that_dies_half_way_starts_over(monkeypatch):
    a = await make_tenant()
    await a.webhook("*")
    await a.emit(EventType.TASK_CREATED)

    async def dies(*_args, **_kwargs):
        raise asyncio.CancelledError

    with monkeypatch.context() as patch:
        patch.setattr(dispatcher, "enqueue", dies)  # after the delivery was written
        with pytest.raises(asyncio.CancelledError):
            await dispatch_once([consumer])
    assert await a.rows(WebhookDelivery) == []
    assert await dispatch_once([consumer]) == 1
    assert len(await a.rows(WebhookDelivery)) == 1


async def test_one_bad_event_does_not_hold_up_the_others():
    a = await make_tenant()
    bad, good = await a.emit(EventType.TASK_CREATED), await a.emit(EventType.LEAD_CREATED)

    def fussy(event):
        if event.id == bad.id:
            raise RuntimeError("boom")
        return ()

    assert await dispatch_once([fussy]) == 1
    waiting = {e.id: e.dispatched_at is None for e in await a.rows(Event)}
    assert waiting == {bad.id: True, good.id: False}


async def test_subscriptions_choose_types_and_never_see_the_platforms():
    a = await make_tenant()
    by_type = {w: await a.webhook(w) for w in ("*", "call.*", "call.ended", "brief.*")}
    await a.webhook("*", is_active=False)
    await a.emit(EventType.CALL_ENDED)
    async with system_session() as session:
        await emit(session, EventType.SYSTEM_WORKER_LOST)
    await dispatch_once()
    got = {d.subscription_id for d in await a.rows(WebhookDelivery)}
    assert got == {by_type[w].id for w in ("*", "call.*", "call.ended")}
    assert not any(s.startswith("system") for s in SUBSCRIBABLE) and not matches("system.job_dead", ["*"])


# -- system.job_dead -------------------------------------------------------------


async def _dead_events(kind: str) -> list[Event]:
    async with system_session() as session:
        rows = await session.execute(
            select(Event).where(Event.type == "system.job_dead", Event.payload["kind"].astext == kind)
        )
        return list(rows.scalars())


@pytest.mark.parametrize("how", ["fails", "dies"])
async def test_a_dead_job_tells_the_platform_and_not_the_tenant(how):
    a, kind = await make_tenant(), f"test.{uuid.uuid4().hex}"
    with a.scope():
        async with session_scope() as session:
            await enqueue(session, kind, {}, key="k", run_at=T0, max_attempts=1)
    (job,) = await queue.claim("one", kinds=[kind], limit=1, now=T0)
    later = T0 + timedelta(seconds=120)
    if how == "fails":
        assert await queue.fail(job, "ValueError: the caller said 4821", now=later)
        assert not await queue.fail(job, "again", now=later)
    else:
        assert await queue.claim("two", kinds=[kind], limit=1, now=later) == []
    (event,) = await _dead_events(kind)
    assert event.workspace_id is None and event.payload["workspace_id"] == a.workspace_id
    assert event.payload["error"] == ("ValueError" if how == "fails" else "the runner died")
    assert await a.rows(Event) == []


# -- receipts --------------------------------------------------------------------


async def test_a_provider_event_is_handled_once_and_again_after_a_failure():
    event_id, now = uuid.uuid4().hex, FakeClock().now()

    async def handle(*, fail: bool = False) -> bool:
        async with system_session() as session:
            new = await first_time(session, "razorpay", event_id, now=now)
            if fail:
                raise RuntimeError
            await asyncio.sleep(0.05)  # the effect
            return new

    with pytest.raises(RuntimeError):
        await handle(fail=True)
    assert sorted(await asyncio.gather(*(handle() for _ in range(4)))) == [False, False, False, True]
    async with system_session() as session:
        rows = await session.execute(select(WebhookReceipt).where(WebhookReceipt.event_id == event_id))
        assert len(rows.all()) == 1
        assert await first_time(session, "telegram", event_id, now=now)
        long = [f"{event_id}{'x' * 120}{end}" for end in "ab"]  # only the end differs
        assert [await first_time(session, "telegram", i, now=now) for i in (*long, *long)] == [
            True, True, False, False,
        ]


# -- one tenant's bad events ------------------------------------------------------


def _fails_for(bad, error=RuntimeError):
    def fussy(event):
        if event.workspace_id == bad.workspace_id:
            raise error("boom: private words")
        return ()

    return fussy


async def test_a_backlog_of_bad_events_holds_up_nobody_else():
    mallory, victim = await make_tenant(), await make_tenant()
    await victim.webhook("*")
    for _ in range(dispatcher.BATCH + 5):
        await mallory.emit(EventType.TASK_CREATED)
    await victim.emit(EventType.PIN_LOCKED)
    await dispatch_once([_fails_for(mallory)])
    assert len(await victim.rows(WebhookDelivery)) == 1


async def test_a_bad_event_waits_longer_each_time_and_then_is_dead():
    a, clock = await make_tenant(), FakeClock(datetime.now(timezone.utc))
    event = await a.emit(EventType.TASK_CREATED)
    consumers = [_fails_for(a)]
    for wait in dispatcher.BACKOFF_S:
        assert await dispatch_once(consumers, clock=clock) == 0
        clock.advance(wait - 1)
        before = (await a.rows(Event))[0].dispatch_attempts
        await dispatch_once(consumers, clock=clock)  # not due yet
        assert (await a.rows(Event))[0].dispatch_attempts == before
        clock.advance(1)
    await dispatch_once(consumers, clock=clock)
    (row,) = await a.rows(Event)
    assert row.dispatch_attempts == len(dispatcher.BACKOFF_S) + 1
    assert row.dead_at is not None and row.dispatched_at is None and row.dispatch_error == "RuntimeError"
    async with system_session() as session:
        told = (
            await session.execute(
                select(Event).where(Event.type == "system.event_dead", Event.subject_id == str(event.id))
            )
        ).scalar_one()
    assert told.payload["workspace_id"] == a.workspace_id and "private words" not in str(told.payload)
    clock.advance(10 * 86_400)
    await dispatch_once(clock=clock)  # nothing is wrong any more, but it was given up
    assert (await a.rows(Event))[0].dispatched_at is None


async def test_a_failure_inside_the_database_keeps_the_rest_of_the_batch(monkeypatch):
    bad, good = await make_tenant(), await make_tenant()
    await good.webhook("*")
    await bad.emit(EventType.TASK_CREATED)
    await good.emit(EventType.TASK_CREATED)
    real = dispatcher._dispatch

    async def breaks(session, event, consumers, now):
        if event.workspace_id == bad.workspace_id:
            event.type = "x" * 100
            await session.flush()
        await real(session, event, consumers, now)

    monkeypatch.setattr(dispatcher, "_dispatch", breaks)
    assert await dispatch_once() == 1
    assert len(await good.rows(WebhookDelivery)) == 1
    assert (await bad.rows(Event))[0].dispatch_attempts == 1


async def test_a_large_backlog_takes_turns_with_other_workspaces():
    loud, modest = await make_tenant(), await make_tenant()
    for _ in range(12):
        await loud.emit(EventType.TASK_CREATED)
    await modest.emit(EventType.TASK_CREATED)
    await dispatch_once(limit=4)
    assert (await modest.rows(Event))[0].dispatched_at is not None


# -- redaction: the words around it decide -----------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "mera पिन 482913 hai", "ओटीपी है 4821", "पिन नंबर 4 8 2 9 1 3", "पासवर्ड 482913", "PIN is 4-8-2-9-1-3",
        "pin 4829 13", "PIN is 123456789", "pin: 4.8.2.9", "verification code 4821", "पिन ४८२९१३",
    ],
)
def test_spoken_codes_are_taken_out(text):
    clean = scrub({"summary": text})["summary"]
    assert REDACTED in clean and not re.search(r"\d", clean)


@pytest.mark.parametrize(
    "payload",
    [
        {"token_amount": 50000}, {"booking_token": 5000}, {"token_money": "5,000"}, {"queueToken": 12},
        {"token_number": "12"}, {"captured": {"pin": "560001", "token_amount": 5}},
        {"address": "MG Road", "pin": 560001}, {"city": "Pune", "pin": "411 001"},
        {"s": "The otp token amount is 50000"}, {"s": "पिन कोड 560001"}, {"s": "PIN code: 560001"},
    ],
)
def test_money_and_postal_codes_are_kept(payload):
    assert scrub(payload) == payload


@pytest.mark.parametrize(
    "payload", [{"pin": "560001"}, {"captured": {"pin": "4821"}}, {"city": "Pune", "pin": "48291375"}, {"token": "5"}, {"state": "locked", "pin": "482913"},
                {"reset_token": "482913"}, {"booking_token": "tok-a8f3k2"}]
)
def test_in_doubt_a_code_is_taken_out(payload):
    assert REDACTED in str(scrub(payload))


# -- retention -----------------------------------------------------------------------


async def test_old_events_deliveries_and_receipts_are_deleted(monkeypatch):
    from control_plane.events import retention
    from core.config.settings import Settings

    a, now = await make_tenant(), datetime.now(timezone.utc)
    hook = await a.webhook("*")
    old, fresh = now - timedelta(days=31), now - timedelta(days=29)
    made = {}
    for name, at, status in (
        ("old", old, "delivered"), ("old pending", old, "pending"), ("old waiting", old, None),
        ("old unsent", old, "none"), ("fresh", fresh, "dead"),
    ):
        event = await a.emit(EventType.CALL_ENDED, payload={"n": name}, occurred_at=at)
        made[name] = event.id
        async with system_session() as session:
            row = await session.get(Event, event.id)
            row.dispatched_at = None if status is None else at
        if status not in (None, "none"):
            await a.add(WebhookDelivery(subscription_id=hook.id, event_id=event.id, status=status))
    ids = [uuid.uuid4().hex for _ in range(2)]
    async with system_session() as session:
        await first_time(session, "razorpay", ids[0], now=now - timedelta(days=181))
        await first_time(session, "razorpay", ids[1], now=now - timedelta(days=100))

    async def receipts():
        async with system_session() as session:
            rows = await session.execute(
                select(WebhookReceipt.event_id).where(WebhookReceipt.event_id.in_(ids))
            )
            return set(rows.scalars())

    settings = Settings(event_retention_days=0, webhook_receipt_retention_days=0)
    monkeypatch.setattr(retention, "get_settings", lambda: settings)
    await retention.purge_once(clock=FakeClock(now))
    assert len(await a.rows(Event)) == 5 and len(await receipts()) == 2  # 0 keeps them for good

    settings.event_retention_days, settings.webhook_receipt_retention_days = 30, 180
    monkeypatch.setattr(retention, "BATCH", 1)
    await retention.purge_once(clock=FakeClock(now))
    assert {e.payload["n"] for e in await a.rows(Event)} == {"old pending", "old waiting", "fresh"}
    assert len(await a.rows(WebhookDelivery)) == 2 and await receipts() == {ids[1]}


async def test_finished_jobs_are_deleted(monkeypatch):
    from control_plane.events import retention
    from core.config.settings import Settings

    a, now = await make_tenant(), datetime.now(timezone.utc)
    for name, status, age in (
        ("old", "done", 31), ("old dead", "dead", 31), ("fresh", "done", 29), ("waiting", "queued", None),
        ("running", "running", None),
    ):
        finished = now - timedelta(days=age) if age else None
        await a.add(Job(kind=name, status=status, finished_at=finished, created_at=now - timedelta(days=99)))
    settings = Settings(job_retention_days=0)
    monkeypatch.setattr(retention, "get_settings", lambda: settings)
    await retention.purge_once(clock=FakeClock(now))
    assert len(await a.rows(Job)) == 5
    settings.job_retention_days = 30
    await retention.purge_once(clock=FakeClock(now))
    assert [j.kind for j in await a.rows(Job)] == ["fresh", "waiting", "running"]


# -- replaying what was given up ----------------------------------------------------


async def _dead_event(tenant) -> int:
    event = await tenant.emit(EventType.CALL_ENDED, payload={"phone_number": "+919800000001"})
    async with system_session() as session:
        row = await session.get(Event, event.id)
        row.dead_at, row.dispatch_attempts, row.dispatch_error = datetime.now(timezone.utc), 6, "RuntimeError"
    return event.id


async def test_a_dead_event_can_be_replayed_twice_and_arrives_once():
    a = await make_tenant()
    await a.webhook("*")
    event_id = await _dead_event(a)
    assert await dispatch_once([consumer]) == 0
    assert await asyncio.gather(*(dispatcher.replay([event_id]) for _ in range(3))) in (
        [1, 0, 0], [0, 1, 0], [0, 0, 1],
    )
    (row,) = await a.rows(Event)
    assert (row.dead_at, row.dispatch_attempts, row.dispatch_error) == (None, 0, None)
    assert await dispatch_once([consumer]) == 1
    assert await dispatcher.replay([event_id]) == 0  # it went out
    assert await dispatch_once([consumer]) == 0
    assert len(await a.rows(WebhookDelivery)) == len(await jobs_of(a)) == 1


async def test_admins_list_and_replay_dead_events_without_seeing_their_content():
    from httpx import ASGITransport, AsyncClient

    from control_plane.main import app

    a = await make_tenant()
    event_id = await _dead_event(a)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listed = await client.get("/api/v1/admin/events/dead")
        (mine,) = [e for e in listed.json() if e["id"] == event_id]
        assert mine["type"] == "call.ended" and mine["workspace_id"] == a.workspace_id
        assert mine["dispatch_error"] == "RuntimeError" and "9800000001" not in listed.text
        path = f"/api/v1/admin/events/{event_id}/replay"
        assert [(await client.post(path)).json() for _ in range(2)] == [{"replayed": True}, {"replayed": False}]
        assert (await client.post(f"/api/v1/admin/events/{2**62}/replay")).status_code == 404
        assert (await client.post(f"/api/v1/admin/events/{2**70}/replay")).status_code == 422


async def test_the_replay_command(capsys):
    from scripts import replay_events

    a = await make_tenant()
    ids = [await _dead_event(a) for _ in range(3)]
    await replay_events.run([], every=False)
    shown = capsys.readouterr().out
    assert all(str(i) in shown for i in ids) and "9800000001" not in shown
    assert await replay_events.run(ids[:1], every=False) == 1
    assert await replay_events.run([], every=True) >= 2
    assert await replay_events.run(ids, every=False) == 0
