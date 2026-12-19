"""Turns series briefs into the calls they stand for (ARCHITECTURE §4.1, §5.5).

A series never dials. ``next_attempt_at`` is its next occurrence, which is worked
out here when it is empty (a new series, or one whose rule was edited). Shortly before
that time an ordinary brief is made for it (key ``occ:{series}:{iso}``, so never
twice), which the dialer then treats like any other. Creating them late means
that an edit, a pause or a cancel of the series reaches the next call.

An occurrence that was past when its series was edited or resumed is never made.
After an outage only the latest missed occurrence is made. If that is too late
to ring, the dialer fails it, and the owner hears once and not once per day.

The series is ``done`` when no occurrence is left and every one has ended.
"""

from __future__ import annotations

import itertools
import logging
from collections.abc import Iterator
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs import settle
from control_plane.db.models import CallBrief
from control_plane.db.session import session_scope
from control_plane.events.types import EventType
from control_plane.tenancy.queries import get_scoped
from control_plane.tenancy.scope import system_scope, with_scope
from core.briefs.contract import TERMINAL_BRIEF_STATUSES, BriefEvent, BriefStatus, next_brief_status
from core.briefs.schedule import occurrences_after
from core.utils.clock import Clock, system_clock

logger = logging.getLogger(__name__)

AHEAD = timedelta(minutes=10)
#: A new series made for "now" still gets the occurrence that has just passed.
JUST_NOW = timedelta(minutes=2)
#: Between "start now" and the row being written.
SLACK = timedelta(seconds=5)
BATCH = 200

#: What an occurrence takes over from its series.
_COPIED = (
    "workspace_id", "user_id", "created_by", "kind", "preset", "requested_purpose", "self_demo",
    "campaign_id", "agent_id", "contact_id", "lead_id", "target_phone", "target_name",
    "target_language", "target_timezone", "tz", "retry_max", "priority",
)


async def materialise_once(*, clock: Clock = system_clock) -> int:
    """Make the occurrences that are near. Returns how many. Safe to run in parallel."""
    now = clock.now()
    with system_scope("scheduler.series"):
        async with session_scope() as session:
            found = (
                await session.execute(
                    select(CallBrief.id, CallBrief.workspace_id)
                    .where(
                        CallBrief.is_series,
                        CallBrief.status == BriefStatus.SCHEDULED,
                        CallBrief.paused_at.is_(None),
                        or_(
                            CallBrief.next_attempt_at.is_(None),
                            CallBrief.next_attempt_at <= now + AHEAD,
                            and_(CallBrief.expires_at.is_not(None), CallBrief.expires_at < now),
                        ),
                    )
                    .order_by(CallBrief.next_attempt_at.asc().nulls_last())
                    .limit(BATCH)
                )
            ).all()
    made = 0
    for series_id, workspace_id in found:
        try:
            with with_scope(workspace_id):
                async with session_scope() as session:
                    made += await _advance(session, series_id, now)
        except Exception:  # noqa: BLE001 - one bad series must not stop the others
            logger.exception("series %s could not be advanced", series_id)
    return made


async def _advance(session: AsyncSession, series_id: str, now: datetime) -> bool:
    series = await get_scoped(session, CallBrief, series_id, for_update=True)
    if series is None or series.status != BriefStatus.SCHEDULED or series.paused_at is not None:
        return False
    try:
        tz, start = settle.schedule_of(series).timezone, series.run_at or series.created_at
        last = await _last_made(session, series)
        # Nothing before this was promised by the series as it is now.
        fresh = last is None and series.version == 1
        since = min(series.updated_at, now) - (JUST_NOW if fresh else SLACK)
        if series.next_attempt_at is None:
            coming = _occurrences(series, start, tz, max(last, since) if last else since)
            series.next_attempt_at, series.updated_at = next(coming, None), now
        due = series.next_attempt_at
        if due is None or due > now + AHEAD:
            return await _close(session, series, now)
        latest, following = due, None
        for following in _occurrences(series, start, tz, due):
            if due > now or following > now:
                break
            latest, following = following, None  # it has passed as well
    except (ValueError, TypeError, ArithmeticError) as exc:
        logger.error("series %s: %s", series.id, type(exc).__name__)
        await settle.fail(session, series, "INVALID_RECURRENCE", now=now)
        return False
    if latest != due and due >= since:
        logger.error("series %s: occurrences from %s until %s were missed", series.id, due, latest)

    made = False
    if latest >= since and not settle.has_lapsed(series, latest):
        made = await _occur(session, series, latest)
    # ``updated_at`` on this clock: it tells apart what somebody changed later.
    series.next_attempt_at, series.updated_at = following, now
    return made


async def _last_made(session: AsyncSession, series: CallBrief) -> datetime | None:
    last = await session.execute(
        select(func.max(CallBrief.run_at)).where(
            CallBrief.parent_brief_id == series.id,
            CallBrief.idempotency_key.like(f"occ:{series.id}:%"),
        )
    )
    return last.scalar_one()


def _occurrences(series: CallBrief, start: datetime, tz: str, after: datetime) -> Iterator[datetime]:
    coming = occurrences_after(series.recurrence or "", start=start, tz=tz, after=after)
    return itertools.takewhile(lambda at: not settle.has_lapsed(series, at), coming)


async def _occur(session: AsyncSession, series: CallBrief, at: datetime) -> bool:
    spec = dict(series.spec or {})
    spec["schedule"] = {
        **(spec.get("schedule") or {}), "run_at": at.isoformat(), "recurrence": None, "expires_at": None,
    }
    spec["parent_brief_id"] = series.id
    spec["idempotency_key"] = None
    added = await session.execute(
        insert(CallBrief)
        .values(
            **{name: getattr(series, name) for name in _COPIED},
            status=BriefStatus.SCHEDULED,
            parent_brief_id=series.id,
            root_brief_id=series.root_brief_id or series.id,
            spec=spec,
            run_at=at,
            next_attempt_at=at,
            idempotency_key=f"occ:{series.id}:{at.isoformat()}",
        )
        .on_conflict_do_nothing(constraint="uq_brief_idempotency")
        .returning(CallBrief.id)
    )
    return added.scalar_one_or_none() is not None


async def _close(session: AsyncSession, series: CallBrief, now: datetime) -> bool:
    """``done`` once nothing is left to come or to finish."""
    if series.next_attempt_at is not None:
        if not settle.has_lapsed(series, now):
            return False
        series.next_attempt_at = None
    live = (
        await session.execute(
            select(func.count(CallBrief.id)).where(
                CallBrief.parent_brief_id == series.id,
                CallBrief.status.not_in(tuple(TERMINAL_BRIEF_STATUSES)),
            )
        )
    ).scalar_one()
    if not live:
        series.status = next_brief_status(series.status, BriefEvent.SERIES_COMPLETE)
        series.completed_at = now
        await settle.announce(session, EventType.BRIEF_COMPLETED, series, now=now)
    return False


__all__ = ["AHEAD", "materialise_once"]
