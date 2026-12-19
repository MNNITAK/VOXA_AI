"""Deletes old events, deliveries, receipts and finished jobs (ARCHITECTURE §8).

They hold phone numbers and summaries of calls, so they are kept only as long as
``EVENT_RETENTION_DAYS``, ``WEBHOOK_RECEIPT_RETENTION_DAYS`` and
``JOB_RETENTION_DAYS`` say; 0 keeps them.
An event that still has to be dispatched or delivered stays until that is over.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from sqlalchemy import delete, or_, select, tuple_

from control_plane.db.models import Event, Job, WebhookDelivery, WebhookReceipt
from control_plane.db.session import session_scope
from control_plane.tenancy.scope import system_scope
from core.config.enums import JobStatus
from core.config.settings import get_settings
from core.utils.clock import Clock, system_clock

logger = logging.getLogger(__name__)

EVERY_S = 6 * 3600.0
#: Rows per transaction, so that nobody waits long for a lock.
BATCH = 1_000


async def purge_once(*, clock: Clock = system_clock) -> int:
    """Delete everything past its time. Returns how many rows went."""
    settings, now, gone = get_settings(), clock.now(), 0
    for days, delete_batch in (
        (settings.event_retention_days, _events),
        (settings.webhook_receipt_retention_days, _receipts),
        (settings.job_retention_days, _jobs),
    ):
        while days > 0:
            count = await delete_batch(now - timedelta(days=days))
            gone += count
            if count < BATCH:
                break
    if gone:
        logger.info("deleted %d old events, receipts and jobs", gone)
    return gone


async def _events(before: datetime) -> int:
    waiting = select(WebhookDelivery.id).where(
        WebhookDelivery.event_id == Event.id, WebhookDelivery.status == "pending"
    )
    with system_scope("events.purge"):
        async with session_scope() as session:
            ids = (
                await session.execute(
                    select(Event.id)
                    .where(
                        Event.occurred_at < before,
                        or_(Event.dispatched_at.is_not(None), Event.dead_at.is_not(None)),
                        ~waiting.exists(),
                    )
                    .order_by(Event.occurred_at)
                    .limit(BATCH)
                    .with_for_update(skip_locked=True)
                )
            ).scalars().all()
            if ids:
                await session.execute(delete(WebhookDelivery).where(WebhookDelivery.event_id.in_(ids)))
                await session.execute(delete(Event).where(Event.id.in_(ids)))
    return len(ids)


async def _receipts(before: datetime) -> int:
    key = tuple_(WebhookReceipt.provider, WebhookReceipt.event_id)
    with system_scope("events.purge"):
        async with session_scope() as session:
            rows = (
                await session.execute(
                    select(WebhookReceipt.provider, WebhookReceipt.event_id)
                    .where(WebhookReceipt.received_at < before)
                    .limit(BATCH)
                )
            ).all()
            if rows:
                await session.execute(delete(WebhookReceipt).where(key.in_([tuple(row) for row in rows])))
    return len(rows)


async def _jobs(before: datetime) -> int:
    with system_scope("events.purge"):
        async with session_scope() as session:
            old = select(Job.id).where(
                Job.finished_at < before, Job.status.in_((JobStatus.DONE, JobStatus.DEAD))
            )
            ids = (await session.execute(old.order_by(Job.finished_at).limit(BATCH))).scalars().all()
            if ids:
                await session.execute(delete(Job).where(Job.id.in_(ids)))
    return len(ids)


async def run(stop: asyncio.Event, *, alive: Callable[[], None] = lambda: None) -> None:
    while not stop.is_set():
        try:
            await purge_once()
            alive()
        except Exception:  # noqa: BLE001 - the next pass deletes it
            logger.exception("could not delete old events")
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), EVERY_S)
