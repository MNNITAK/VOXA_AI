"""Signed deliveries to the endpoints a workspace registered (ARCHITECTURE §8).

``webhook_deliveries`` is the queue. Claiming a delivery counts the attempt and
pushes ``next_attempt_at`` past the longest possible request, in a transaction
that commits **before** the request. So nothing is sent twice at once, and a
delivery whose sender died comes up again by itself.

That means **at least once**: if we die after the endpoint answered and before we
wrote it down, it gets the event again. The repeat is recognisable: the signed
body and ``X-Voxa-Event-Id`` carry the same id, and ``X-Voxa-Attempt`` is
above 1. Receivers drop ids they have seen.

Every request goes through :mod:`core.utils.outbound`: HTTPS only, public
addresses only, connected to the address that was checked, no redirects, bounded
in time and size.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import json
import logging
import time
from collections import Counter
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.crypto import VaultError, decrypt
from control_plane.db.models import Event, WebhookDelivery, WebhookSubscription
from control_plane.db.session import session_scope
from control_plane.events import outbox
from control_plane.events.types import EventType
from control_plane.jobs.turns import deal
from control_plane.tenancy.queries import get_scoped
from control_plane.tenancy.scope import require_tenant_scope, system_scope, with_scope
from core.utils import outbound
from core.utils.clock import Clock, system_clock

logger = logging.getLogger(__name__)

#: Wait after the 1st, 2nd, ... failed attempt. One more failure and it is dead.
BACKOFF_S = (60, 300, 1_800, 7_200, 43_200)
MAX_ATTEMPTS = len(BACKOFF_S) + 1
#: Failed attempts in a row, over all its deliveries, that switch an endpoint off.
DISABLE_AFTER = 20
MAX_PER_WORKSPACE = 10
#: An answer that took longer is slow, even a good one. The workspace then gets
#: one request at a time until an answer is quick, and an endpoint that is slow
#: this often in a row is switched off: it would keep others waiting for a slot.
SLOW_S = 5.0
SLOW_LIMIT = 20
#: A timeout, a failed connection or a slow answer counts only if another
#: workspace's endpoint answered within this time. Otherwise our own network
#: may be down, and the busiest endpoints would be switched off first.
PROOF_S = 60.0
#: Presses of the "send a test" button per workspace.
TESTS_PER_HOUR = 20

#: Longer than a request may take, so a live sender never overlaps its successor.
LEASE_S = outbound.TIMEOUT_S * 3
POLL_S = 1.0
SLOTS = 16
#: Requests at once for one workspace, so that its slow endpoint holds up only itself.
PER_WORKSPACE = 3
#: Inside the 10 s Docker waits before killing the process. What is cut off here
#: is sent again after its lease.
SHUTDOWN_S = 8.0

PENDING, DELIVERED, DEAD = "pending", "delivered", "dead"


@dataclass(frozen=True)
class Claimed:
    id: int
    workspace_id: str
    #: 1 for the first try. Also the fence: a later claim has a higher one.
    attempt: int


@dataclass(frozen=True)
class Result:
    ok: bool
    status_code: int | None = None
    #: Safe to show the owner. Never contains what the endpoint answered.
    error: str | None = None
    slow: bool = False


# --------------------------------------------------------------------------- #
#  The request
# --------------------------------------------------------------------------- #


def build_body(
    *, event_uid: str, type: str, occurred_at: datetime, subject_type: str | None,
    subject_id: str | None, data: dict[str, Any],
) -> bytes:
    """The same event gives the same bytes on every attempt."""
    return json.dumps(
        {
            "id": event_uid,
            "type": type,
            "occurred_at": occurred_at.isoformat(),
            "subject": {"type": subject_type, "id": subject_id},
            "data": data,
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()


async def send(
    url: str, secret: str, body: bytes, *, event_uid: str, event_type: str, attempt: int,
    delivery: str, now: datetime,
) -> Result:
    """One signed POST. Never raises for anything the endpoint does."""
    started = time.monotonic()
    result = await _send(
        url, secret, body, event_uid=event_uid, event_type=event_type, attempt=attempt, delivery=delivery, now=now
    )
    return replace(result, slow=time.monotonic() - started >= SLOW_S)


async def _send(
    url: str, secret: str, body: bytes, *, event_uid: str, event_type: str, attempt: int,
    delivery: str, now: datetime,
) -> Result:
    headers = {
        "Content-Type": "application/json",
        "User-Agent": "Voxa-Webhooks/1",
        "X-Voxa-Event": event_type,
        "X-Voxa-Event-Id": event_uid,
        "X-Voxa-Delivery": delivery,
        "X-Voxa-Attempt": str(attempt),
        **outbound.sign(secret, int(now.timestamp()), body),
    }
    try:
        response = await outbound.post(url, body=body, headers=headers)
    except outbound.UnsafeURL as exc:
        return Result(False, error=str(exc))
    except outbound.ResponseTooLarge:
        return Result(False, error="The endpoint's answer was too large.")
    except (TimeoutError, httpx.TimeoutException):
        return Result(False, error=f"The endpoint did not answer within {outbound.TIMEOUT_S:.0f} seconds.")
    except (httpx.HTTPError, httpx.InvalidURL, httpx.StreamError, OSError) as exc:
        # The type only: the message may repeat the URL, and with it a key in its query.
        return Result(False, error=f"The connection failed ({type(exc).__name__}).")
    if 200 <= response.status < 300:
        return Result(True, response.status)
    why = " Redirects are not followed." if 300 <= response.status < 400 else ""
    return Result(False, response.status, f"The endpoint answered {response.status}.{why}")


# --------------------------------------------------------------------------- #
#  The queue
# --------------------------------------------------------------------------- #


async def claim(
    now: datetime, *, limit: int, busy: Mapping[str, int] | None = None,
    served: Mapping[str, int] | None = None, slow: Collection[str] = (),
) -> list[Claimed]:
    """Take due deliveries of any workspace, counting the attempt before it is made.

    A workspace has at most :data:`PER_WORKSPACE` requests running, over all
    processes. ``busy`` is what this one knows to be running, ``served`` when each
    workspace had its last turn (a counter), ``slow`` who gets one at a time.
    """
    due = (WebhookDelivery.status == PENDING, WebhookDelivery.next_attempt_at <= now)
    claimed: list[Claimed] = []
    with system_scope("webhooks.claim"):
        async with session_scope() as session:
            # One claim at a time, or two would count the same running requests.
            await session.execute(
                select(func.pg_advisory_xact_lock(func.hashtextextended("webhooks.claim", 0)))
            )
            waiting = await session.execute(
                select(
                    WebhookDelivery.workspace_id, func.count(), func.min(WebhookDelivery.next_attempt_at)
                )
                .where(*due)
                .group_by(WebhookDelivery.workspace_id)
            )
            waiting = [tuple(row) for row in waiting]
            if not waiting:
                return []
            in_flight = await session.execute(
                select(WebhookDelivery.workspace_id, func.count())
                .where(WebhookDelivery.status == PENDING, WebhookDelivery.leased_until > now)
                .group_by(WebhookDelivery.workspace_id)
            )
            turns = deal(
                waiting,
                limit=limit,
                running=Counter(dict(tuple(row) for row in in_flight)) | Counter(busy or {}),  # the larger
                served=served or {},
                cap=lambda workspace: 1 if workspace in slow else PER_WORKSPACE,
            )
            if not turns:
                return []
            turn = (
                func.row_number()
                .over(
                    partition_by=WebhookDelivery.workspace_id,
                    order_by=(WebhookDelivery.next_attempt_at, WebhookDelivery.id),
                )
                .label("turn")
            )
            ranked = (
                select(WebhookDelivery.id, turn)
                .where(*due, WebhookDelivery.workspace_id.in_(turns))
                .subquery()
            )
            rows = (
                await session.execute(
                    select(WebhookDelivery)
                    .join(ranked, ranked.c.id == WebhookDelivery.id)
                    .where(ranked.c.turn <= case(turns, value=WebhookDelivery.workspace_id, else_=0), *due)
                    .order_by(ranked.c.turn, WebhookDelivery.id)
                    .with_for_update(skip_locked=True, of=WebhookDelivery)
                )
            ).scalars()
            for row in rows:
                row.attempts += 1
                row.next_attempt_at = row.leased_until = now + timedelta(seconds=LEASE_S)
                claimed.append(Claimed(row.id, row.workspace_id, row.attempts))
    return claimed


async def deliver(claimed: Claimed, *, clock: Clock = system_clock) -> Result | None:
    """Make one claimed attempt and write down how it went. Runs in its workspace's scope.

    None if no request was made.
    """
    with with_scope(claimed.workspace_id):
        async with session_scope() as session:
            found = (
                await session.execute(
                    select(WebhookDelivery, WebhookSubscription, Event)
                    .join(WebhookSubscription, WebhookSubscription.id == WebhookDelivery.subscription_id)
                    .join(Event, Event.id == WebhookDelivery.event_id)
                    .where(WebhookDelivery.id == claimed.id, WebhookDelivery.attempts == claimed.attempt)
                )
            ).one_or_none()
        if found is None:
            return None  # the endpoint was deleted, or somebody else has taken over
        _, subscription, event = found
        if not subscription.is_active:
            await _close(claimed, "The endpoint is switched off.")
            return None
        try:
            secret = decrypt(subscription.secret_ciphertext)
        except VaultError:
            logger.error("webhook %s: its signing secret cannot be read", subscription.id)
            await _close(claimed, "The signing secret cannot be read. Delete the endpoint and add it again.")
            return None
        result = await send(
            subscription.url,
            secret,
            build_body(
                event_uid=event.event_uid, type=event.type, occurred_at=event.occurred_at,
                subject_type=event.subject_type, subject_id=event.subject_id, data=event.payload,
            ),
            event_uid=event.event_uid,
            event_type=event.type,
            attempt=claimed.attempt,
            delivery=str(claimed.id),
            now=clock.now(),
        )
        await _record(claimed, subscription.id, result, clock.now())
        return result


def _mine(claimed: Claimed):
    return (
        WebhookDelivery.id == claimed.id,
        WebhookDelivery.attempts == claimed.attempt,
        WebhookDelivery.status == PENDING,
    )


async def _close(claimed: Claimed, reason: str) -> None:
    """Give up without a request. The attempt was not made, so it does not count."""
    async with session_scope() as session:
        await session.execute(
            update(WebhookDelivery)
            .where(*_mine(claimed))
            .values(
                status=DEAD, next_attempt_at=None, leased_until=None, last_error=reason,
                attempts=claimed.attempt - 1,
            )
        )


async def _network_works(session: AsyncSession, workspace_id: str, since: datetime, now: datetime) -> bool:
    """Whether another workspace's endpoint answered quickly since ``since``, and just now.

    If nobody's does, the trouble is probably ours.
    """
    await session.flush()
    others = select(WebhookDelivery.id).where(
        WebhookDelivery.answered_at > max(since, now - timedelta(seconds=PROOF_S)),
        WebhookDelivery.workspace_id != workspace_id,
    )
    with system_scope("webhooks.network"):
        return (await session.execute(others.limit(1))).first() is not None


async def _record(claimed: Claimed, subscription_id: str, result: Result, now: datetime) -> None:
    values: dict[str, Any] = {
        "last_status_code": result.status_code, "last_error": result.error, "leased_until": None,
    }
    answered = result.status_code is not None and not result.slow
    if answered:
        values["answered_at"] = now
    if result.ok:
        values |= {"status": DELIVERED, "delivered_at": now, "next_attempt_at": None}
    elif claimed.attempt >= MAX_ATTEMPTS:
        values |= {"status": DEAD, "next_attempt_at": None}
    else:
        values["next_attempt_at"] = now + timedelta(seconds=BACKOFF_S[claimed.attempt - 1])
    async with session_scope() as session:
        written = await session.execute(update(WebhookDelivery).where(*_mine(claimed)).values(**values))
        if written.rowcount != 1:
            return
        subscription = await get_scoped(session, WebhookSubscription, subscription_id, for_update=True)
        if subscription is None:
            return
        if result.ok and not result.slow:
            subscription.consecutive_failures = subscription.consecutive_slow = 0
            subscription.trouble_since = None
            return
        since = subscription.trouble_since = subscription.trouble_since or now
        if not answered and not await _network_works(session, claimed.workspace_id, since, now):
            return  # perhaps our own outage: held against nobody
        subscription.consecutive_failures = 0 if result.ok else subscription.consecutive_failures + 1
        subscription.consecutive_slow = subscription.consecutive_slow + 1 if result.slow else 0
        failing = subscription.consecutive_failures >= DISABLE_AFTER
        if subscription.is_active and (failing or subscription.consecutive_slow >= SLOW_LIMIT):
            subscription.is_active = False
            subscription.disabled_at = now
            subscription.disabled_reason = (
                f"Switched off after {DISABLE_AFTER} failed deliveries in a row. Last: {result.error}"
                if failing
                else f"Switched off because it was too slow: {SLOW_LIMIT} answers in a row took more than "
                f"{SLOW_S:.0f} seconds. Answer first and do the work afterwards."
            )
            logger.warning("webhook %s switched off: %s", subscription_id, "failing" if failing else "slow")
            await outbox.emit(
                session,
                EventType.WEBHOOK_DISABLED,
                subject_type="webhook",
                subject_id=subscription_id,
                # The host only: the rest of the URL may hold a key.
                payload={
                    "host": httpx.URL(subscription.url).host,
                    "failures": DISABLE_AFTER if failing else SLOW_LIMIT,
                    "reason": "failing" if failing else "slow",
                },
                occurred_at=now,
            )


async def redeliver(session: AsyncSession, delivery: WebhookDelivery, *, now: datetime) -> None:
    """Send a finished delivery once more, with the same event id and a higher attempt."""
    if delivery.status == PENDING:
        raise ValueError("this delivery is still being tried")
    subscription = await get_scoped(session, WebhookSubscription, delivery.subscription_id)
    if subscription is None or not subscription.is_active:
        raise ValueError("switch the endpoint on first")
    delivery.status, delivery.next_attempt_at, delivery.delivered_at = PENDING, now, None


# --------------------------------------------------------------------------- #
#  The loop
# --------------------------------------------------------------------------- #


class WebhookSender:
    """Sends due deliveries, at most :data:`SLOTS` at a time. Several may run."""

    def __init__(self, *, clock: Clock = system_clock, slots: int = SLOTS) -> None:
        self.clock = clock
        self.slots = slots
        self._running: dict[asyncio.Task[None], str] = {}
        #: Per workspace: the number of its last turn, and whether its last answer was slow.
        self._served: dict[str, int] = {}
        self._turn = itertools.count(1)
        self._slow: set[str] = set()

    async def run(self, stop: asyncio.Event, *, alive: Callable[[], None] = lambda: None) -> None:
        """``alive`` is called after every pass, unless all slots are stuck."""
        before: set[asyncio.Task[None]] = set()
        while not stop.is_set():
            started = 0
            try:
                started = await self._start_due()
                if len(self._running) < self.slots or set(self._running) != before:
                    alive()
                before = set(self._running)
            except Exception:  # noqa: BLE001 - the database may be away for a while
                logger.exception("could not claim webhook deliveries")
            if started and len(self._running) < self.slots:
                continue
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), POLL_S)
        if self._running:
            _, late = await asyncio.wait(self._running, timeout=SHUTDOWN_S)
            for task in late:
                task.cancel()
            await asyncio.gather(*late, return_exceptions=True)

    async def drain(self) -> int:
        """Send everything due now and wait for it. For tests and scripts."""
        total = 0
        while started := await self._start_due():
            total += started
            await asyncio.gather(*self._running)
        return total

    async def _start_due(self) -> int:
        free = self.slots - len(self._running)
        if free <= 0:
            return 0
        claimed = await claim(
            self.clock.now(), limit=free, busy=Counter(self._running.values()), served=self._served,
            slow=self._slow,
        )
        for item in claimed:
            self._served[item.workspace_id] = next(self._turn)
            task = asyncio.create_task(self._deliver(item), name=f"webhook-{item.id}")
            self._running[task] = item.workspace_id
            task.add_done_callback(lambda done: self._running.pop(done, None))
        return len(claimed)

    async def _deliver(self, item: Claimed) -> None:
        try:
            result = await deliver(item, clock=self.clock)
            if result is not None:
                (self._slow.add if result.slow else self._slow.discard)(item.workspace_id)
        except Exception:  # noqa: BLE001 - the lease runs out and it is claimed again
            logger.exception("webhook delivery %s: attempt %d was lost", item.id, item.attempt)
