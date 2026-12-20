"""Fans committed events out: the reading half of the outbox (ARCHITECTURE §8).

Each event is handled once, in one transaction that writes its webhook
deliveries and internal jobs and marks it dispatched. A crash before the commit
leaves it as it was, so the next pass does it again from the start. An event that
cannot be dispatched is tried again later and later, and then given up.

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
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Event, WebhookDelivery, WebhookSubscription
from control_plane.db.session import session_scope
from control_plane.events.outbox import emit
from control_plane.events.types import EventType, matches
from control_plane.jobs import enqueue
from control_plane.tenancy.scope import system_scope, with_scope
from core.utils.clock import Clock, system_clock

logger = logging.getLogger(__name__)

POLL_S = 1.0
BATCH = 100
#: Wait after the 1st, 2nd, ... failure to dispatch. One more and it is dead.
BACKOFF_S = (5, 30, 300, 1_800, 7_200)


@dataclass(frozen=True)
class HandlerJob:
    """A job an event leads to. Keyed ``{name}:{event_uid}``, so it exists once."""

    name: str
    kind: str
    payload: dict[str, Any] = field(default_factory=dict)
    max_attempts: int = 5
    #: Lower runs first.
    priority: int = 100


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
            for event in await _waiting(session, now, limit):
                # Read now: a failure in the database makes the row unreadable.
                event_id, workspace_id, type, attempt = (
                    event.id, event.workspace_id, event.type, event.dispatch_attempts + 1,
                )
                try:
                    async with session.begin_nested():
                        with _scope_of(event):
                            await _dispatch(session, event, consumers, now)
                    done += 1
                except Exception as exc:  # noqa: BLE001 - one bad event must not stop the others
                    logger.exception("could not dispatch event %s (attempt %d)", event_id, attempt)
                    await _put_off(session, event_id, workspace_id, type, attempt, exc, now)
    return done


async def _waiting(session: AsyncSession, now: datetime, limit: int) -> Sequence[Event]:
    """The next events, taking turns between workspaces: no backlog holds up another's."""
    due = (
        Event.dispatched_at.is_(None),
        Event.dead_at.is_(None),
        or_(Event.next_dispatch_at.is_(None), Event.next_dispatch_at <= now),
    )
    turn = func.row_number().over(partition_by=Event.workspace_id, order_by=Event.id).label("turn")
    ranked = select(Event.id, turn).where(*due).subquery()
    return (
        await session.execute(
            select(Event)
            .join(ranked, ranked.c.id == Event.id)
            .where(*due)
            .order_by(ranked.c.turn, Event.id)
            .limit(limit)
            .with_for_update(skip_locked=True, of=Event)
        )
    ).scalars().all()


async def _put_off(
    session: AsyncSession, event_id: int, workspace_id: str | None, type: str, attempt: int,
    error: Exception, now: datetime,
) -> None:
    """Try again later, or give the event up and tell the platform's admins."""
    # The class only: the message may quote the payload.
    values: dict[str, Any] = {"dispatch_attempts": attempt, "dispatch_error": type_name(error)}
    dead = attempt > len(BACKOFF_S)
    if dead:
        values["dead_at"] = now
    else:
        values["next_dispatch_at"] = now + timedelta(seconds=BACKOFF_S[attempt - 1])
    await session.execute(
        update(Event)
        .where(Event.id == event_id)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if dead and type != EventType.SYSTEM_EVENT_DEAD:  # which would report itself for ever
        await emit(
            session,
            EventType.SYSTEM_EVENT_DEAD,
            subject_type="event",
            subject_id=str(event_id),
            payload={"event_id": event_id, "type": type, "workspace_id": workspace_id, "error": type_name(error)},
            occurred_at=now,
        )


async def dead_events(limit: int = 200) -> Sequence[Event]:
    """What was given up, newest first."""
    with system_scope("events.replay"):
        async with session_scope() as session:
            rows = await session.execute(
                select(Event).where(Event.dead_at.is_not(None)).order_by(Event.dead_at.desc()).limit(limit)
            )
            return rows.scalars().all()


async def replay(event_ids: Sequence[int] | None) -> int:
    """Give dead events (None: all of them) another round of tries. Returns how many.

    Safe to repeat: only a dead event changes, and a dead one was never dispatched.
    Its deliveries and jobs exist once per event whatever happens.
    """
    which = [Event.dead_at.is_not(None), Event.dispatched_at.is_(None)]
    if event_ids is not None:
        which.append(Event.id.in_(event_ids))
    with system_scope("events.replay"):
        async with session_scope() as session:
            done = await session.execute(
                update(Event)
                .where(*which)
                .values(dead_at=None, dispatch_attempts=0, next_dispatch_at=None, dispatch_error=None)
                .execution_options(synchronize_session=False)
            )
    logger.info("%d dead events are dispatched again", done.rowcount)
    return done.rowcount


def type_name(error: Exception) -> str:
    return error.__class__.__name__[:80]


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
                priority=job.priority,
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
    stop: asyncio.Event,
    consumers: Sequence[Consumer] = (),
    *,
    clock: Clock = system_clock,
    alive: Callable[[], None] = lambda: None,
) -> None:
    """Dispatch until ``stop`` is set. ``alive`` is called after every pass."""
    while not stop.is_set():
        try:
            done = await dispatch_once(consumers, clock=clock)
            alive()
            if done == BATCH:
                continue
        except Exception:  # noqa: BLE001 - the database may be away for a while
            logger.exception("event dispatcher failed")
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), POLL_S)
