"""Signed webhook deliveries: retried, buried, marked when repeated, never to a private address (§8)."""

# ruff: noqa: F811  (pytest fixtures)
from __future__ import annotations

import asyncio
import os
from datetime import timedelta

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import httpx  # noqa: E402
import pytest  # noqa: E402
from sqlalchemy import update  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

from control_plane.db.models import (  # noqa: E402
    DEFAULT_WORKSPACE_ID,
    Event,
    WebhookDelivery,
    WebhookSubscription,
)
from control_plane.db.session import session_scope  # noqa: E402
from control_plane.events import webhooks  # noqa: E402
from control_plane.events.dispatcher import dispatch_once  # noqa: E402
from control_plane.events.outbox import emit  # noqa: E402
from control_plane.events.types import EventType  # noqa: E402
from control_plane.events.webhooks import BACKOFF_S, LEASE_S, MAX_ATTEMPTS, WebhookSender  # noqa: E402
from control_plane.main import app  # noqa: E402
from control_plane.tenancy import with_scope  # noqa: E402
from core.utils.clock import FakeClock, system_clock  # noqa: E402
from tests.db import system_session  # noqa: E402
from tests.events import PUBLIC_IP, endpoint, make_tenant, quiet, verify  # noqa: E402, F401

pytestmark = pytest.mark.usefixtures("quiet")
API = "/api/v1/webhooks"


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock(system_clock.now())


async def one_delivery(clock, **kwargs):
    """``(tenant, subscription)`` with one ``call.ended`` due now."""
    tenant = await make_tenant()
    hook = await tenant.webhook("*", **kwargs)
    await tenant.emit(EventType.CALL_ENDED, subject_type="call", subject_id="c1", payload={"नाम": "x"})
    await dispatch_once(clock=clock)
    return tenant, hook


async def test_a_delivery_is_signed_and_goes_to_the_checked_address(endpoint, clock):
    tenant, _ = await one_delivery(clock, host="hooks.example.com")
    assert await WebhookSender(clock=clock).drain() == 1
    (request,) = endpoint.requests
    assert (request.url.host, request.headers["host"]) == (PUBLIC_IP, "hooks.example.com")
    assert request.extensions["sni_hostname"] == "hooks.example.com"
    (event,) = await tenant.rows(Event)
    assert verify(request) == {
        "id": event.event_uid, "type": "call.ended", "occurred_at": event.occurred_at.isoformat(),
        "subject": {"type": "call", "id": "c1"}, "data": {"नाम": "x"},
    }
    assert request.headers["x-voxa-event-id"] == event.event_uid
    assert (request.headers["x-voxa-event"], request.headers["x-voxa-attempt"]) == ("call.ended", "1")
    (row,) = await tenant.rows(WebhookDelivery)
    assert (row.status, row.attempts, row.last_status_code) == ("delivered", 1, 200)
    with pytest.raises(AssertionError):
        verify(request, "another secret")
    assert await WebhookSender(clock=clock).drain() == 0


async def test_failures_are_retried_on_schedule_and_then_the_delivery_is_dead(endpoint, clock):
    endpoint.status, endpoint.body = 500, b"internal detail"
    tenant, _ = await one_delivery(clock)
    for wait in BACKOFF_S:
        assert await WebhookSender(clock=clock).drain() == 1
        (row,) = await tenant.rows(WebhookDelivery)
        assert row.status == "pending" and row.next_attempt_at == clock.now() + timedelta(seconds=wait)
        clock.advance(wait - 1)
        assert await WebhookSender(clock=clock).drain() == 0
        clock.advance(1)
    assert await WebhookSender(clock=clock).drain() == 1
    (row,) = await tenant.rows(WebhookDelivery)
    assert (row.status, row.attempts, row.next_attempt_at) == ("dead", MAX_ATTEMPTS, None)
    assert row.last_error == "The endpoint answered 500."  # and nothing of what it said
    assert [r.headers["x-voxa-attempt"] for r in endpoint.requests] == list("123456")
    assert len({r.content for r in endpoint.requests}) == 1
    clock.advance(10 * 86_400)
    assert await WebhookSender(clock=clock).drain() == 0


async def test_a_sender_that_dies_after_sending_repeats_it_recognisably(endpoint, clock, monkeypatch):
    """The answer came but was never written down: the worst moment for a restart."""
    tenant, _ = await one_delivery(clock)
    with monkeypatch.context() as patch:

        async def killed(*_args):
            raise asyncio.CancelledError

        patch.setattr(webhooks, "_record", killed)
        sender = WebhookSender(clock=clock)
        await sender._start_due()
        await asyncio.gather(*sender._running, return_exceptions=True)
    assert (await tenant.rows(WebhookDelivery))[0].status == "pending"

    # Not while the first request could still be running.
    assert await WebhookSender(clock=clock).drain() == 0
    clock.advance(LEASE_S)
    assert await WebhookSender(clock=clock).drain() == 1
    first, second = endpoint.requests
    assert verify(first)["id"] == verify(second)["id"] and first.content == second.content
    assert first.headers["x-voxa-event-id"] == second.headers["x-voxa-event-id"]
    assert [r.headers["x-voxa-attempt"] for r in (first, second)] == ["1", "2"]
    assert (await tenant.rows(WebhookDelivery))[0].status == "delivered"


async def test_a_sender_that_dies_before_sending_loses_nothing(endpoint, clock):
    await one_delivery(clock)
    assert len(await webhooks.claim(clock.now(), limit=5)) == 1  # and then the process is gone
    clock.advance(LEASE_S)
    await WebhookSender(clock=clock).drain()
    assert len(endpoint.requests) == 1


async def test_parallel_senders_send_once(endpoint, clock):
    tenant, _ = await one_delivery(clock)
    for _ in range(9):
        await tenant.emit(EventType.TASK_CREATED)
    await dispatch_once(clock=clock)
    await asyncio.gather(*(WebhookSender(clock=clock).drain() for _ in range(5)))
    ids = [r.headers["x-voxa-event-id"] for r in endpoint.requests]
    assert len(ids) == len(set(ids)) == 10


async def test_a_late_result_does_not_overwrite_the_next_attempt(endpoint, clock):
    tenant, hook = await one_delivery(clock)
    (old,) = await webhooks.claim(clock.now(), limit=5)
    clock.advance(LEASE_S)
    (new,) = await webhooks.claim(clock.now(), limit=5)
    assert (old.attempt, new.attempt) == (1, 2)
    with tenant.scope():
        await webhooks._record(old, hook.id, webhooks.Result(True, 200), clock.now())
    assert (await tenant.rows(WebhookDelivery))[0].status == "pending"
    await webhooks.deliver(old, clock=clock)
    assert endpoint.requests == []


@pytest.mark.parametrize("address", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "100.64.0.1", "::ffff:10.0.0.1"])
async def test_a_name_that_turns_private_is_never_called(endpoint, clock, address):
    """DNS rebinding: public when it was first called, private later."""
    endpoint.addresses, endpoint.status = [[PUBLIC_IP], [address]], 503
    tenant, _ = await one_delivery(clock)
    await WebhookSender(clock=clock).drain()
    assert len(endpoint.requests) == 1
    clock.advance(BACKOFF_S[0])
    await WebhookSender(clock=clock).drain()
    assert len(endpoint.requests) == 1
    (row,) = await tenant.rows(WebhookDelivery)
    assert (row.status, row.attempts) == ("pending", 2) and "public internet address" in row.last_error


@pytest.mark.parametrize(
    "setup,error",
    [
        ({"status": 302, "headers": {"location": "http://169.254.169.254/"}}, "Redirects are not followed"),
        ({"body": b"x" * 1_000_001}, "too large"),
        ({"error": httpx.ConnectError("https://secret.example.com/?key=url-key")}, "ConnectError"),
        ({"error": httpx.ReadTimeout("slow")}, "did not answer"),
    ],
)
async def test_what_an_endpoint_can_do_wrong(endpoint, clock, setup, error):
    for name, value in setup.items():
        setattr(endpoint, name, value)
    tenant, _ = await one_delivery(clock)
    await WebhookSender(clock=clock).drain()
    assert len(endpoint.requests) == 1
    (row,) = await tenant.rows(WebhookDelivery)
    assert row.status == "pending" and error in row.last_error and "url-key" not in row.last_error


async def test_an_endpoint_that_keeps_failing_is_switched_off_and_the_owner_told(endpoint, clock):
    endpoint.status = 500
    tenant, _ = await one_delivery(clock, consecutive_failures=18)
    await tenant.emit(EventType.TASK_CREATED)
    await tenant.emit(EventType.TASK_CREATED)
    await dispatch_once(clock=clock)
    for _ in range(3):  # one after the other
        (item,) = await webhooks.claim(clock.now(), limit=1)
        await webhooks.deliver(item, clock=clock)
    assert len(endpoint.requests) == 2
    (row,) = await tenant.rows(WebhookSubscription)
    assert not row.is_active and row.disabled_at and "20 failed" in row.disabled_reason
    (told,) = [e for e in await tenant.rows(Event) if e.type == "webhook.disabled"]
    assert "url-key" not in str(told.payload)
    assert (await tenant.rows(WebhookDelivery))[-1].last_error == "The endpoint is switched off."
    assert await dispatch_once(clock=clock) == 1  # the notice itself goes to no switched-off endpoint
    assert len(await tenant.rows(WebhookDelivery)) == 3


async def test_success_resets_the_count(endpoint, clock):
    tenant, _ = await one_delivery(clock, consecutive_failures=19)
    await WebhookSender(clock=clock).drain()
    assert (await tenant.rows(WebhookSubscription))[0].consecutive_failures == 0


async def test_one_workspace_cannot_take_every_slot(clock):
    loud, modest = await make_tenant(), await make_tenant()
    for tenant, count in ((loud, 30), (modest, 1)):
        await tenant.webhook("*")
        for _ in range(count):
            await tenant.emit(EventType.TASK_CREATED)
    await dispatch_once(clock=clock)
    taken = await webhooks.claim(clock.now(), limit=16)
    assert {c.workspace_id for c in taken} == {loud.workspace_id, modest.workspace_id}
    assert len(taken) == webhooks.PER_WORKSPACE + 1
    assert await webhooks.claim(clock.now(), limit=16) == []


# -- the API ---------------------------------------------------------------------


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c
        for hook in (await c.get(API)).json():
            await c.delete(f"{API}/{hook['id']}")


async def make(client, **over):
    return await client.post(API, json={"url": "https://hooks.example.com/x", "event_types": ["call.*"], **over})


async def test_the_secret_is_shown_once_and_signs(client, endpoint):
    made = (await make(client)).json()
    secret = made["secret"]
    assert secret.startswith("whsec_") and secret not in made["secret_hint"]
    for path in (API, f"{API}/{made['id']}"):
        assert secret not in (await client.get(path)).text
    async with system_session() as session:
        assert secret not in (await session.get(WebhookSubscription, made["id"])).secret_ciphertext

    endpoint.status = 418
    answer = (await client.post(f"{API}/{made['id']}/test")).json()
    assert answer == {"ok": False, "status_code": 418, "error": "The endpoint answered 418."}
    assert verify(endpoint.requests[0], secret)["type"] == "webhook.test"


@pytest.mark.parametrize(
    "over",
    [
        {"url": "http://hooks.example.com/"}, {"url": "https://127.0.0.1/"}, {"url": "https://[::1]/"},
        {"url": "https://169.254.169.254/latest"}, {"url": "https://u:p@example.com/"}, {"url": "nonsense"},
        {"event_types": []}, {"event_types": ["system.job_dead"]}, {"event_types": ["system.*"]},
        {"event_types": ["nope"]}, {"secret": "mine"},
    ],
)
async def test_bad_endpoints_are_refused(client, over):
    assert (await make(client, **over)).status_code == 422
    made = (await make(client)).json()["id"]
    assert (await client.patch(f"{API}/{made}", json=over)).status_code == 422


async def test_parallel_requests_cannot_pass_the_limit(client):
    answers = await asyncio.gather(*(make(client) for _ in range(13)))
    assert sorted(a.status_code for a in answers) == [201] * 10 + [409] * 3


async def test_redelivery_keeps_the_event_and_counts_on(client, endpoint):
    made = (await make(client)).json()
    with with_scope(DEFAULT_WORKSPACE_ID):
        async with session_scope() as session:
            event = await emit(session, EventType.CALL_ENDED)
    await dispatch_once()
    page = (await client.get(f"{API}/{made['id']}/deliveries")).json()
    (item,) = page["items"]
    path = f"{API}/deliveries/{item['id']}/redeliver"
    assert (page["total"], item["event_uid"], item["status"]) == (1, event.event_uid, "pending")
    assert (await client.post(path)).status_code == 409

    await WebhookSender().drain()
    assert (await client.post(path)).json()["status"] == "pending"
    await WebhookSender().drain()
    assert [r.headers["x-voxa-attempt"] for r in endpoint.requests] == ["1", "2"]
    assert {verify(r, made["secret"])["id"] for r in endpoint.requests} == {event.event_uid}

    off = await client.patch(f"{API}/{made['id']}", json={"is_active": False})
    assert off.json()["is_active"] is False
    assert (await client.post(path)).status_code == 409


async def test_the_test_button_cannot_be_used_as_a_hammer(client, endpoint, monkeypatch):
    monkeypatch.setattr("control_plane.security.ratelimit.HOUR_S", 7200)  # a counter of its own
    made = (await make(client)).json()
    codes = [(await client.post(f"{API}/{made['id']}/test")).status_code for _ in range(webhooks.TESTS_PER_HOUR + 3)]
    assert codes.count(429) >= 3 and len(endpoint.requests) == codes.count(200) <= webhooks.TESTS_PER_HOUR


async def _yes(*_args) -> bool:
    return True


# -- slow receivers ----------------------------------------------------------------


async def test_the_limit_per_workspace_holds_across_processes(clock):
    tenant = await make_tenant()
    await tenant.webhook("*")
    for _ in range(12):
        await tenant.emit(EventType.TASK_CREATED)
    await dispatch_once(clock=clock)
    claims = await asyncio.gather(*(webhooks.claim(clock.now(), limit=2) for _ in range(4)))
    taken = [item for claimed in claims for item in claimed]
    assert len(taken) == webhooks.PER_WORKSPACE

    async with system_session() as session:  # one finished, the others are still out
        row = await session.get(WebhookDelivery, taken[0].id)
        row.status, row.leased_until = "delivered", None
    assert len(await webhooks.claim(clock.now(), limit=16)) == 1
    clock.advance(LEASE_S)  # their senders are gone
    assert len(await webhooks.claim(clock.now(), limit=16)) == webhooks.PER_WORKSPACE


async def test_waiting_for_a_retry_takes_no_place(endpoint, clock):
    endpoint.status = 500
    tenant, _ = await one_delivery(clock)
    for _ in range(webhooks.PER_WORKSPACE - 1):
        await tenant.emit(EventType.TASK_CREATED)
    await dispatch_once(clock=clock)
    await WebhookSender(clock=clock).drain()
    clock.advance(BACKOFF_S[0] - 5)
    for _ in range(5):
        await tenant.emit(EventType.TASK_CREATED)
    await dispatch_once(clock=clock)
    assert len(await webhooks.claim(clock.now(), limit=16)) == webhooks.PER_WORKSPACE


async def test_workspaces_take_turns_whoever_waited_longest(clock, monkeypatch):
    """Twenty slow workspaces with a backlog, and one event that came last."""
    order = []

    async def slow(item, *, clock):
        order.append(item.workspace_id)
        await asyncio.sleep(0.01)
        async with system_session() as session:
            (await session.get(WebhookDelivery, item.id)).status = "delivered"

    monkeypatch.setattr(webhooks, "deliver", slow)
    monkeypatch.setattr(webhooks, "POLL_S", 0.01)
    crowd = [await make_tenant() for _ in range(20)]
    for tenant in crowd:
        await tenant.webhook("*")
        for _ in range(6):
            await tenant.emit(EventType.TASK_CREATED)
    late = await make_tenant()
    await late.webhook("*")
    await late.emit(EventType.TASK_CREATED)
    while await dispatch_once(clock=clock):
        pass
    stop = asyncio.Event()
    running = asyncio.create_task(WebhookSender(clock=clock, slots=4).run(stop))
    while late.workspace_id not in order and len(order) < 121:
        await asyncio.sleep(0.01)
    stop.set()
    await running
    assert order.index(late.workspace_id) <= len(crowd)  # one turn each, not their backlog


async def _somebody_else_answers(clock) -> None:
    """Proof that our own network works."""
    other = await make_tenant()
    hook = await other.webhook("*", is_active=False)
    event = await other.emit(EventType.TASK_CREATED)
    await other.add(
        WebhookDelivery(
            subscription_id=hook.id, event_id=event.id, status="delivered", answered_at=clock.now()
        )
    )


@pytest.mark.parametrize("error", [httpx.ConnectError("down"), httpx.ReadTimeout("slow")])
async def test_our_own_outage_switches_nobodys_endpoint_off(endpoint, clock, error):
    async with system_session() as session:  # what other tests left behind
        await session.execute(update(WebhookDelivery).values(answered_at=None))
    await _somebody_else_answers(clock)  # just before it began
    clock.advance(1)
    endpoint.error = error
    tenant, _ = await one_delivery(clock)
    for _ in range(webhooks.DISABLE_AFTER + 10):
        await tenant.emit(EventType.TASK_CREATED)
    await dispatch_once(clock=clock)
    await WebhookSender(clock=clock).drain()
    (row,) = await tenant.rows(WebhookSubscription)
    assert row.is_active and len(endpoint.requests) > webhooks.DISABLE_AFTER

    endpoint.error, endpoint.status = None, 500  # back, and the first answer is a bad one
    clock.advance(BACKOFF_S[0])
    (item, *_) = await webhooks.claim(clock.now(), limit=1)
    await webhooks.deliver(item, clock=clock)
    assert (await tenant.rows(WebhookSubscription))[0].is_active


async def test_an_endpoint_that_is_down_while_others_answer_is_switched_off(endpoint, clock):
    endpoint.error = httpx.ConnectError("down")
    tenant, _ = await one_delivery(clock)
    for _ in range(webhooks.DISABLE_AFTER + 10):
        await tenant.emit(EventType.TASK_CREATED)
    await dispatch_once(clock=clock)
    (item,) = await webhooks.claim(clock.now(), limit=1)
    await webhooks.deliver(item, clock=clock)
    clock.advance(1)
    await _somebody_else_answers(clock)
    await WebhookSender(clock=clock).drain()
    assert not (await tenant.rows(WebhookSubscription))[0].is_active


async def test_an_endpoint_that_is_always_slow_is_slowed_down_and_then_switched_off(endpoint, clock, monkeypatch):
    monkeypatch.setattr(webhooks, "SLOW_S", 0.0)
    monkeypatch.setattr(webhooks, "_network_works", _yes)
    tenant, _ = await one_delivery(clock)
    for _ in range(webhooks.SLOW_LIMIT + 2):
        await tenant.emit(EventType.TASK_CREATED)
    await dispatch_once(clock=clock)
    sender = WebhookSender(clock=clock)
    assert await sender._start_due() == webhooks.PER_WORKSPACE
    await asyncio.gather(*sender._running)
    assert await sender._start_due() == 1  # one at a time from now on
    await asyncio.gather(*sender._running)
    await sender.drain()
    (row,) = await tenant.rows(WebhookSubscription)
    assert not row.is_active and "too slow" in row.disabled_reason
    assert len(endpoint.requests) == webhooks.SLOW_LIMIT
    (told,) = [e for e in await tenant.rows(Event) if e.type == "webhook.disabled"]
    assert told.payload["reason"] == "slow"


async def test_one_quick_answer_clears_the_slow_count(endpoint, clock):
    tenant, _ = await one_delivery(clock, consecutive_slow=webhooks.SLOW_LIMIT - 1)
    await WebhookSender(clock=clock).drain()
    assert (await tenant.rows(WebhookSubscription))[0].consecutive_slow == 0
