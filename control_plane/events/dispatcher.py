"""Fans committed events out: the reading half of the outbox (ARCHITECTURE §8).

Each event is handled once, in one transaction that writes its webhook
deliveries and internal jobs and marks it dispatched. A crash before the commit
leaves it as it was, so the next pass does it again from the start.

An event goes only to subscriptions of its own workspace: they are read in that
workspace's scope. ``system.*`` events belong to none and reach no webhook.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable, Iterable, Sequence
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Event, WebhookDelivery, WebhookSubscription
from control_plane.db.session import session_scope
from control_plane.events.types import matches
from control_plane.jobs import enqueue
from control_plane.tenancy.scope import system_scope, with_scope
from core.utils.clock import Clock, system_clock

logger = logging.getLogger(__name__)

POLL_S = 1.0
BATCH = 100


@dataclass(frozen=True)
class HandlerJob:
    """A job an event leads to. Keyed ``{name}:{event_uid}``, so it exists once."""

    name: str
    kind: str
    payload: dict[str, Any] = field(default_factory=dict)
    max_attempts: int = 5


#: Looks at an event and says which jobs it leads to. Must not do any I/O.
Consumer = Callable[[Event], Iterable[HandlerJob]]


async def dispatch_once(
    consumers: Sequence[Consumer] = (), *, clock: Clock = system_clock, limit: int = BATCH
) -> int:
    """Dispatch what is waiting. Returns how many events were. Safe to run in parallel."""
    now = clock.now()
    done = 0
    with system_scope("events.dispatch"):
        async with session_scope() as session:
            events = (
                await session.execute(
                    select(Event)
                    .where(Event.dispatched_at.is_(None))
                    .order_by(Event.id)
                    .limit(limit)
                    .with_for_update(skip_locked=True)
                )
            ).scalars().all()
            for event in events:
                try:
                    async with session.begin_nested():
                        with _scope_of(event):
                            await _dispatch(session, event, consumers, now)
                    done += 1
                except Exception:  # noqa: BLE001 - one bad event must not stop the others
                    logger.exception("could not dispatch event %s", event.id)
    return done


def _scope_of(event: Event) -> AbstractContextManager[Any]:
    return with_scope(event.workspace_id) if event.workspace_id else system_scope("events.dispatch")


async def _dispatch(
    session: AsyncSession, event: Event, consumers: Sequence[Consumer], now: datetime
) -> None:
    if event.workspace_id:
        await _queue_deliveries(session, event, now)
    for consumer in consumers:
        for job in consumer(event):
            await enqueue(
                session,
                job.kind,
                {**job.payload, "event_id": event.id},
                key=f"{job.name}:{event.event_uid}",
                run_at=now,
                max_attempts=job.max_attempts,
            )
    event.dispatched_at = now
    await session.flush()


async def _queue_deliveries(session: AsyncSession, event: Event, now: datetime) -> None:
    subscriptions = (
        await session.execute(
            select(WebhookSubscription.id, WebhookSubscription.event_types).where(
                WebhookSubscription.is_active
            )
        )
    ).all()
    for subscription_id, wanted in subscriptions:
        if matches(event.type, wanted):
            await queue_delivery(session, subscription_id, event, now=now)


async def queue_delivery(
    session: AsyncSession, subscription_id: str, event: Event, *, now: datetime
) -> None:
    """Deliver ``event`` to one subscription of its workspace. At most one delivery each."""
    await session.execute(
        insert(WebhookDelivery)
        .values(
            workspace_id=event.workspace_id,
            subscription_id=subscription_id,
            event_id=event.id,
            status="pending",
            next_attempt_at=now,
        )
        .on_conflict_do_nothing(constraint="uq_delivery_subscription_event")
    )


async def run(
    stop: asyncio.Event, consumers: Sequence[Consumer] = (), *, clock: Clock = system_clock
) -> None:
    """Dispatch until ``stop`` is set."""
    while not stop.is_set():
        try:
            if await dispatch_once(consumers, clock=clock) == BATCH:
                continue
        except Exception:  # noqa: BLE001 - the database may be away for a while
            logger.exception("event dispatcher failed")
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), POLL_S)
