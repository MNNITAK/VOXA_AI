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
