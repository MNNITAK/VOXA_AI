"""P6 in the background: skips a daily call that would have nothing to tell."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime

from sqlalchemy import select

from control_plane.db.models import CallBrief, Event
from control_plane.db.session import session_scope
from control_plane.events.dispatcher import HandlerJob
from control_plane.events.types import EventType
from control_plane.jobs import ClaimedJob
from control_plane.jobs.features import Feature
from control_plane.personal import daily
from core.briefs.daily import DAILY_PRESETS
from core.utils.clock import system_clock

NEXT_JOB = "daily.next"


async def _check(job: ClaimedJob) -> None:
    await daily.check(job.payload["series_id"], datetime.fromisoformat(job.payload["at"]))


def _rang(event: Event) -> Iterable[HandlerJob]:
    """Each call plans the look at the next one, should a check have been lost."""
    p = event.payload or {}
    if event.type == EventType.BRIEF_DIALING and p.get("preset") in DAILY_PRESETS:
        yield HandlerJob("daily", NEXT_JOB, {"brief_id": p["brief_id"]})


async def _next(job: ClaimedJob) -> None:
    async with session_scope() as session:
        parent = select(CallBrief.root_brief_id).where(CallBrief.id == job.payload["brief_id"]).scalar_subquery()
        query = select(CallBrief).where(CallBrief.id == parent, CallBrief.is_series)
        series = (await session.execute(query)).scalar_one_or_none()
        if series is not None:
            now = system_clock.now()
            await daily.plan_check(session, series, after=now, now=now)


FEATURE = Feature("P6", jobs={daily.CHECK_JOB: _check, NEXT_JOB: _next}, consumers=(_rang,))
