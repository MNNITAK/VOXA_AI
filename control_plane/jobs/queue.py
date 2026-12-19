"""The job table as a queue (ARCHITECTURE §5.6).

A job is enqueued in the caller's transaction, so it exists exactly when the
change it belongs to does. It is claimed with ``FOR UPDATE SKIP LOCKED`` under a
lease that the runner renews. A job whose lease ran out is claimed again:
handlers run **at least once** and must be safe to repeat.

``heartbeat``, ``complete`` and ``fail`` are fenced by owner and attempt, so a
runner that lost its lease cannot touch the job of the one that took over.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Job
from control_plane.db.session import session_scope
from control_plane.events.outbox import emit
from control_plane.events.types import EventType
from control_plane.jobs.turns import deal
from control_plane.tenancy.queries import tenant_key
from control_plane.tenancy.scope import Scope, get_scope, system_scope
from core.config.enums import JobStatus

logger = logging.getLogger(__name__)

LEASE_S = 60.0
#: First retry delay; doubles per attempt up to :data:`BACKOFF_MAX_S`.
BACKOFF_BASE_S = 15.0
BACKOFF_MAX_S = 3600.0
#: Stands for the workspace of a platform job, which has none.
PLATFORM = ""


@dataclass(frozen=True)
class ClaimedJob:
    id: int
    kind: str
    payload: dict[str, Any]
    workspace_id: str | None
    #: 1 on the first run.
    attempt: int
    max_attempts: int
    owner: str

    @property
    def is_last_attempt(self) -> bool:
        return self.attempt >= self.max_attempts


async def enqueue(
    session: AsyncSession,
    kind: str,
    payload: dict[str, Any],
    *,
    key: str,
    run_at: datetime,
    priority: int = 100,
    max_attempts: int = 5,
) -> bool:
    """Add a job for the current scope, in ``session``'s transaction.

    ``key`` makes it safe to repeat: False means a job with that key exists
    already, whatever its state. Lower ``priority`` runs first.
    """
    scope = get_scope()
    stmt = (
        insert(Job)
        .values(
            workspace_id=scope.workspace_id if isinstance(scope, Scope) else None,
            kind=kind,
            payload=payload,
            idempotency_key=tenant_key(key),
            run_at=run_at,
            created_at=run_at,
            priority=priority,
            max_attempts=max_attempts,
        )
        .on_conflict_do_nothing(index_elements=["idempotency_key"])
        .returning(Job.id)
    )
    return (await session.execute(stmt)).scalar_one_or_none() is not None


async def claim(
    owner: str, *, kinds: list[str], limit: int, now: datetime, lease_s: float = LEASE_S,
    per_workspace: int | None = None, served: Mapping[str, int] | None = None,
) -> list[ClaimedJob]:
    """Lease up to ``limit`` due jobs of any workspace, abandoned ones included.

    The most urgent first (``priority``); among equals the workspaces take turns
    (:func:`~control_plane.jobs.turns.deal`), so no backlog delays another's job.
    ``per_workspace`` caps what one may have running, over all processes.
    ``served`` is when each workspace last had a turn (a counter).
    """
    due = (
        Job.kind.in_(kinds),
        or_(
            and_(Job.status == JobStatus.QUEUED, Job.run_at <= now),
            and_(Job.status == JobStatus.RUNNING, Job.lease_until < now),
        ),
    )
    whose = func.coalesce(Job.workspace_id, PLATFORM)
    claimed: list[ClaimedJob] = []
    with system_scope("jobs.claim"):
        async with session_scope() as session:
            # One claim at a time, or two would count the same running jobs.
            await session.execute(
                select(func.pg_advisory_xact_lock(func.hashtextextended("jobs.claim", 0)))
            )
            waiting = (
                await session.execute(
                    select(Job.priority, whose, func.count(), func.min(Job.run_at))
                    .where(*due)
                    .group_by(Job.priority, whose)
                )
            ).all()
            if not waiting:
                return []
            running = Counter(
                dict(
                    tuple(row)
                    for row in await session.execute(
                        select(whose, func.count())
                        .where(
                            Job.kind.in_(kinds), Job.status == JobStatus.RUNNING, Job.lease_until >= now
                        )
                        .group_by(whose)
                    )
                )
            )
            mine, left = [], limit
            for priority in sorted({row[0] for row in waiting}):
                turns = deal(
                    [(ws, count, oldest) for level, ws, count, oldest in waiting if level == priority],
                    limit=left, running=running, served=served or {}, cap=lambda _workspace: per_workspace,
                )
                running.update(turns)
                left -= sum(turns.values())
                mine += [(priority, ws, count) for ws, count in turns.items()]
            if not mine:
                return []
            turn = (
                func.row_number()
                .over(partition_by=(Job.priority, whose), order_by=(Job.run_at, Job.id))
                .label("turn")
            )
            ranked = select(Job.id, Job.priority, whose.label("whose"), turn).where(*due).subquery()
            rows = (
                await session.execute(
                    select(Job)
                    .join(ranked, ranked.c.id == Job.id)
                    .where(
                        *due,
                        or_(
                            *(
                                and_(ranked.c.priority == level, ranked.c.whose == ws, ranked.c.turn <= count)
                                for level, ws, count in mine
                            )
                        ),
                    )
                    .order_by(Job.priority, Job.run_at, Job.id)
                    .with_for_update(skip_locked=True, of=Job)
                )
            ).scalars()
            for job in rows:
                if job.attempts >= job.max_attempts:
                    # Its runner died on the last attempt, so nobody called fail().
                    job.status, job.finished_at = JobStatus.DEAD, now
                    job.last_error = job.last_error or "the runner died"
                    logger.error("job %s (%s) is dead: %s", job.id, job.kind, job.last_error)
                    await _report_dead(
                        session, job.id, job.kind, job.workspace_id, job.attempts, job.last_error, now
                    )
                    continue
                job.status, job.attempts = JobStatus.RUNNING, job.attempts + 1
                job.lease_owner, job.lease_until = owner, now + timedelta(seconds=lease_s)
                claimed.append(
                    ClaimedJob(
                        id=job.id,
                        kind=job.kind,
                        payload=job.payload,
                        workspace_id=job.workspace_id,
                        attempt=job.attempts,
                        max_attempts=job.max_attempts,
                        owner=owner,
                    )
                )
    return claimed


async def _report_dead(
    session: AsyncSession,
    job_id: int,
    kind: str,
    workspace_id: str | None,
    attempts: int,
    error: str,
    now: datetime,
) -> None:
    """Tell the platform's admins, in the transaction that buries the job."""
    await emit(
        session,
        EventType.SYSTEM_JOB_DEAD,
        subject_type="job",
        subject_id=str(job_id),
        payload={
            "job_id": job_id,
            "kind": kind,
            "workspace_id": workspace_id,
            "attempts": attempts,
            # The exception's name. Its message may quote what a customer said.
            "error": error.partition(":")[0][:80],
        },
        occurred_at=now,
    )


async def _update_owned(job: ClaimedJob, **values: Any) -> bool:
    with system_scope("jobs.update"):
        async with session_scope() as session:
            result = await session.execute(
                update(Job)
                .where(
                    Job.id == job.id,
                    Job.status == JobStatus.RUNNING,
                    Job.lease_owner == job.owner,
                    Job.attempts == job.attempt,
                )
                .values(**values)
            )
            if result.rowcount != 1:
                return False
            if values.get("status") == JobStatus.DEAD:
                await _report_dead(
                    session, job.id, job.kind, job.workspace_id, job.attempt, values["last_error"],
                    values["finished_at"],
                )
            return True


async def heartbeat(job: ClaimedJob, *, now: datetime, lease_s: float = LEASE_S) -> bool:
    """Renew the lease. False: the job is somebody else's now."""
    return await _update_owned(job, lease_until=now + timedelta(seconds=lease_s))


async def complete(job: ClaimedJob, *, now: datetime) -> bool:
    return await _update_owned(job, status=JobStatus.DONE, finished_at=now, lease_until=None)


async def fail(job: ClaimedJob, error: str, *, now: datetime) -> bool:
    """Schedule a retry with exponential backoff, or bury the job."""
    error = error[:2000]
    if job.is_last_attempt:
        logger.error("job %s (%s) is dead after %d attempts: %s", job.id, job.kind, job.attempt, error)
        return await _update_owned(
            job, status=JobStatus.DEAD, finished_at=now, lease_until=None, last_error=error
        )
    delay = min(BACKOFF_BASE_S * 2 ** (job.attempt - 1), BACKOFF_MAX_S)
    return await _update_owned(
        job,
        status=JobStatus.QUEUED,
        run_at=now + timedelta(seconds=delay),
        lease_owner=None,
        lease_until=None,
        last_error=error,
    )
