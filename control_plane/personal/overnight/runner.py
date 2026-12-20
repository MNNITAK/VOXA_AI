"""Works through a list in the background (§11.1 P4).

Jobs run at least once, so everything that matters is on the rows: an item is
begun once, a yes is used up in the commit before its action (connectors.deferred),
and an item found half done after a restart is looked up again or, if its yes was
used, reported as "may have gone through". Nothing is ever sent twice.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.connectors import deferred
from control_plane.connectors.deferred import Halted
from control_plane.db.models import Call, DeferredBatch, DeferredTaskRun
from control_plane.db.session import session_scope
from control_plane.jobs import ClaimedJob, queue
from control_plane.personal.overnight import model, service
from control_plane.personal.overnight.service import RUN_JOB
from core.utils.clock import Clock, system_clock

logger = logging.getLogger(__name__)

#: How often to look whether a call that a list was given in has ended.
CALL_WAIT = timedelta(minutes=5)


async def run_list(job: ClaimedJob, clock: Clock = system_clock) -> None:
    batch_id = job.payload["batch_id"]
    if not await _begin(batch_id, job.id, clock):
        return
    try:
        while step_id := await _next(batch_id, clock):
            try:
                await _do(step_id, clock)
            except Halted:
                raise
            except Exception:  # noqa: BLE001
                if not job.is_last_attempt:
                    raise  # the queue tries again later, from this item
                logger.exception("overnight item %s failed", step_id)
                async with session_scope() as session:
                    await service.settle(session, step_id, "failed", why="failed", clock=clock)
    except Halted as stop:
        logger.info("overnight list %s stopped: %s", batch_id, stop.why)
        await _end(batch_id, stop.why, clock)
    else:
        await _end(batch_id, "over", clock)


async def send_report(job: ClaimedJob, clock: Clock = system_clock) -> None:
    """In the morning: whatever is not done by now will not be, and the user is told."""
    async with session_scope() as session:
        batch = await service.require_batch(session, job.payload["batch_id"], for_update=True)
        if batch.status in ("pending", "running"):
            await service.close(session, batch, "over", clock)
        await service.report(session, batch, clock)


async def _begin(batch_id: str, job_id: int, clock: Clock) -> bool:
    async with session_scope() as session:
        batch = await service.require_batch(session, batch_id, for_update=True)
        if batch.status not in ("pending", "running"):
            return False
        if batch.status == "pending" and batch.call_id:
            call = await session.get(Call, batch.call_id)
            if call is not None and call.ended_at is None and clock.now() + CALL_WAIT < batch.report_at:
                # The user is still talking: they may change their mind, and the transcript is not there yet.
                await queue.enqueue(
                    session, RUN_JOB, {"batch_id": batch.id}, key=f"{RUN_JOB}:{batch.id}:{job_id}",
                    run_at=clock.now() + CALL_WAIT,
                )
                return False
            await _check_words(session, batch, (call.transcript if call else None) or [], clock)
        batch.status = "running"
        for step in await service.steps_of(session, batch.id):
            if step.status != "running":
                continue
            if step.spent_at is None:
                step.status = "pending"
            else:
                await service.settle(session, step.id, "needs_input", why="unknown", clock=clock)
    return True


async def _check_words(
    session: AsyncSession, batch: DeferredBatch, transcript: list[dict[str, Any]], clock: Clock
) -> None:
    """A permission is what the user said, not what the model says they did."""
    for step in await service.steps_of(session, batch.id):
        if step.allowed_at and not service.was_said(step.permission or "", transcript):
            step.allowed_at = None
            await service.settle(session, step.id, "needs_input", why="words_not_found", clock=clock)


async def _next(batch_id: str, clock: Clock) -> str | None:
    """Mark the next item as begun. Those that need no model go first, so a spending cap does not hold them up."""
    async with session_scope() as session:
        if (await service.require_batch(session, batch_id)).stop_requested_at is not None:
            raise Halted("stopped")
        query = (
            select(DeferredTaskRun)
            .join(DeferredBatch, DeferredBatch.id == DeferredTaskRun.batch_id)
            .where(
                DeferredTaskRun.batch_id == batch_id, DeferredTaskRun.status == "pending",
                DeferredBatch.status == "running",
            )
            .order_by(DeferredTaskRun.action.is_(None), DeferredTaskRun.step_no)
            .limit(1)
            .with_for_update(of=DeferredTaskRun)
        )
        step = (await session.execute(query)).scalar_one_or_none()
        if step is None:
            return None
        step.status, step.started_at = "running", clock.now()
        return step.id


async def _do(step_id: str, clock: Clock) -> None:
    async with session_scope() as session:
        step = await session.get(DeferredTaskRun, step_id)
        action = step.action
    if action is None:
        await model.work(step_id, clock=clock)
        return
    result = await deferred.execute(step_id, action["tool"], action["args"], wrap=False, clock=clock)
    status, why, text = {
        "ok": ("done", None, result.content),
        "confirm": ("needs_input", "ask", None),
        "unknown": ("needs_input", "unknown", None),
    }.get(result.status, ("failed", "failed", result.content))
    async with session_scope() as session:
        await service.settle(session, step_id, status, why=why, text=text, clock=clock)


async def _end(batch_id: str, why: service.Why, clock: Clock) -> None:
    async with session_scope() as session:
        batch = await service.require_batch(session, batch_id, for_update=True)
        if batch.status == "running":
            await service.close(session, batch, why, clock)
