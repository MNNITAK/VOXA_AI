"""Running what the background loops would (tests start none of them)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import update

from control_plane.db.models import Job
from control_plane.scheduler.dialer import DIAL_JOB
from control_plane.scheduler.loop import dial_runner
from tests.db import system_session


async def park_other_dials(*call_ids: str) -> None:
    """Put off dials other tests left queued: the whole suite shares one queue."""
    async with system_session() as session:
        await session.execute(
            update(Job)
            .where(Job.kind == DIAL_JOB, Job.payload["call_id"].astext.not_in(call_ids))
            .values(run_at=datetime.now(timezone.utc) + timedelta(days=3650))
        )


async def run_dials(*call_ids: str) -> None:
    """Dial these queued calls, and no others, on the registered fake backend."""
    await park_other_dials(*call_ids)
    await dial_runner().drain()
