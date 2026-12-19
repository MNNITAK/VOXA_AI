"""The calls of a series, and what a change of the series does to them (ARCHITECTURE §5.5).

An occurrence is a brief of its own, made some minutes ahead. ``occurrence_at`` is
the time the rule gave it; ``run_at`` differs once somebody has moved it by hand.
The table of what each kind of edit does in each state is in the architecture, and
``tests/test_occurrences.py`` goes through it cell by cell.

Whoever changes a series locks its row, then one occurrence after the other, and
no call or attempt. Every step of a dial needs the occurrence's lock and checks its
status, so a dialer that has just claimed it stops by itself; taking its rows here
could deadlock with it.
"""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs import settle
from control_plane.db.models import BriefAttempt, CallBrief
from control_plane.events.outbox import emit
from control_plane.events.types import EventType
from control_plane.tenancy.queries import get_scoped
from core.briefs.contract import AttemptState, BriefEvent, BriefStatus, next_brief_status
from core.briefs.schedule import occurrences_after

#: Whom an occurrence calls, and what follows from that.
_TARGET = (
    "contact_id", "lead_id", "target_phone", "target_name", "target_language", "target_timezone",
    "requested_purpose", "self_demo",
)
#: What else it takes over from its series.
_CONTENT = ("workspace_id", "user_id", "created_by", "kind", "preset", "campaign_id", "agent_id", "tz",
            "retry_max", "priority")
_BEFORE_SIP = (AttemptState.CLAIMED, AttemptState.DISPATCHING, AttemptState.DISPATCHED)

#: ``failure_reason`` of an occurrence that was cancelled because of its series.
PAUSED, CHANGED = "SERIES_PAUSED", "SERIES_CHANGED"
#: A new series made for "now" still gets the occurrence that has just passed.
JUST_NOW = timedelta(minutes=2)
#: Between "start now" and the row being written.
SLACK = timedelta(seconds=5)


@dataclass(frozen=True)
class Before:
    """What decides about an edit, as it was before it."""

    timing: tuple[Any, ...]
    phone: str
    due: datetime | None

    @classmethod
    def of(cls, series: CallBrief) -> Before:
        return cls(_timing(series), series.target_phone, series.next_attempt_at)


def _timing(series: CallBrief) -> tuple[Any, ...]:
    return series.run_at, series.recurrence, series.tz, series.expires_at


# --------------------------------------------------------------------------- #
#  Make
# --------------------------------------------------------------------------- #


def key_prefix(series_id: str) -> str:
    return f"occ:{series_id}:"


def _of(series: CallBrief):
    return and_(
        CallBrief.parent_brief_id == series.id,
        CallBrief.idempotency_key.like(f"{key_prefix(series.id)}%"),
    )


def _values(series: CallBrief, at: datetime) -> dict[str, Any]:
    spec = dict(series.spec or {})
    spec["schedule"] = {
        **(spec.get("schedule") or {}), "run_at": at.isoformat(), "recurrence": None, "expires_at": None,
    }
    spec["parent_brief_id"] = series.id
    spec["idempotency_key"] = None
    return {
        **{name: getattr(series, name) for name in (*_CONTENT, *_TARGET)},
        "spec": spec,
        "series_version": series.version,
    }


async def make(session: AsyncSession, series: CallBrief, at: datetime) -> bool:
    """The occurrence at ``at``, unless there is one."""
    added = await session.execute(
        insert(CallBrief)
        .values(
            **_values(series, at),
            status=BriefStatus.SCHEDULED,
            parent_brief_id=series.id,
            root_brief_id=series.root_brief_id or series.id,
            occurrence_at=at,
            run_at=at,
            next_attempt_at=at,
            idempotency_key=f"{key_prefix(series.id)}{at.isoformat()}",
        )
        .on_conflict_do_nothing(constraint="uq_brief_idempotency")
        .returning(CallBrief.id)
    )
    return added.scalar_one_or_none() is not None


def coming(series: CallBrief, after: datetime) -> Iterator[datetime]:
    """The times of the series later than ``after``. Raises ValueError for a bad rule."""
    times = occurrences_after(series.recurrence or "", start=_start(series), tz=_tz(series), after=after)
    return itertools.takewhile(lambda at: not settle.has_lapsed(series, at), times)


async def arm(session: AsyncSession, series: CallBrief, *, now: datetime) -> None:
    """Set the next time of a series that has none: it is new, or was resumed.
    Nothing before its last change was promised by the series as it is now."""
    made = (await session.execute(select(CallBrief.id).where(_of(series)).limit(1))).scalar_one_or_none()
    fresh = series.version == 1 and made is None
    floor = min(series.updated_at, now) - (JUST_NOW if fresh else SLACK)
    series.next_attempt_at = await next_time(session, series, after=floor)
    series.updated_at = now


async def next_time(session: AsyncSession, series: CallBrief, *, after: datetime) -> datetime | None:
    """When the series calls next: later than ``after`` and than every occurrence it
    has, and not on a day that had its call at a time the rule no longer gives."""
    last = await _last_served(session, series)
    if last is None:
        return next(coming(series, after), None)
    moved = not _gives(series, last)
    return next(
        (at for at in coming(series, max(last, after)) if not (moved and _day(series, at) == _day(series, last))),
        None,
    )


async def _last_served(session: AsyncSession, series: CallBrief) -> datetime | None:
    """Of the occurrences that stand for their day: those still to come, those that
    rang, and those somebody cancelled by hand."""
    found = await session.execute(
        select(func.max(CallBrief.occurrence_at)).where(
            _of(series),
            or_(
                CallBrief.status.not_in((BriefStatus.FAILED, BriefStatus.CANCELLED)),
                and_(CallBrief.status == BriefStatus.CANCELLED, CallBrief.failure_reason.is_(None)),
                select(BriefAttempt.id).where(BriefAttempt.brief_id == CallBrief.id, _rang()).exists(),
            ),
        )
    )
    return found.scalar_one()


def _rang():
    return and_(BriefAttempt.sip_requested_at.is_not(None), BriefAttempt.refused_at.is_(None))


# --------------------------------------------------------------------------- #
#  Change
# --------------------------------------------------------------------------- #


async def revise(session: AsyncSession, series: CallBrief, before: Before, *, now: datetime) -> None:
    """Apply an edit of ``series``, whose row must be locked, to its occurrences, and
    work out when it calls next."""
    retimed = _timing(series) != before.timing
    renumbered = series.target_phone != before.phone
    for brief in await _unfinished(session, series):
        await _revise_one(session, series, brief, retimed=retimed, renumbered=renumbered, now=now)
    if not retimed and before.due is not None:
        series.next_attempt_at = before.due
        return
    if before.due is not None and _time_on_day_of(series, before.due, now) == before.due:
        # Today's call is not made yet, and its new time has passed.
        if not _gives(series, before.due) and series.paused_at is None:
            await make(session, series, before.due)
    floor = now - (JUST_NOW if before.due is None else SLACK)
    series.next_attempt_at = await next_time(session, series, after=floor)


async def _revise_one(
    session: AsyncSession, series: CallBrief, brief: CallBrief, *, retimed: bool, renumbered: bool, now: datetime
) -> None:
    states, rang = await _attempts(session, brief)
    dialling = brief.status != BriefStatus.SCHEDULED
    own_number = not renumbered and brief.target_phone != series.target_phone
    on_the_phone = dialling and not (brief.status == BriefStatus.DIALING and states[:1] and states[0] in _BEFORE_SIP)

    planned = brief.occurrence_at or brief.run_at
    by_hand = brief.run_at != planned
    at = brief.run_at
    if retimed and not rang and not on_the_phone:
        time_now = _time_on_day_of(series, planned, now)
        if time_now is None and not by_hand:
            return await _drop(session, series, brief, now=now)
        if time_now not in (None, planned):
            brief.occurrence_at = time_now
            brief.idempotency_key = f"{key_prefix(series.id)}{time_now.isoformat()}:{brief.id}"
            at = at if by_hand else time_now

    if on_the_phone or (dialling and not renumbered and at == brief.run_at):
        # It goes on as it is. A retry takes over the rest: see catch_up().
        if own_number:
            brief.series_version = series.version
        return
    if dialling:
        # Claimed, and SIP was not asked yet. The dialer finds it waiting and gives up.
        brief.status = next_brief_status(brief.status, BriefEvent.RETRY)
        brief.attempts_made = max(brief.attempts_made - 1, 0)
        brief.next_attempt_at = now
    if at != brief.run_at:
        brief.run_at = brief.next_attempt_at = at
        brief.deferred_since = brief.failing_since = None
    _take_over(series, brief, own_number=own_number)
    if dialling:
        await settle.announce(
            session, EventType.BRIEF_SCHEDULED, brief, now=now, next_attempt_at=brief.next_attempt_at.isoformat()
        )


def _take_over(series: CallBrief, brief: CallBrief, *, own_number: bool = False) -> None:
    """The contents of the series, but not its times."""
    values = _values(series, brief.run_at)
    if own_number:  # somebody changed it for this occurrence alone
        values = {name: value for name, value in values.items() if name not in _TARGET}
        values["spec"]["target"] = (brief.spec or {}).get("target")
        values["spec"]["self_demo"] = (brief.spec or {}).get("self_demo", False)
    for name, value in values.items():
        setattr(brief, name, value)


async def catch_up(session: AsyncSession, brief: CallBrief) -> None:
    """Before a retry: what the series changed while the phone rang.

    The series is read without a lock. An edit that has not committed is waiting
    for this row, and finds the retry afterwards."""
    if brief.series_version is None or not brief.parent_brief_id:
        return
    series = await get_scoped(session, CallBrief, brief.parent_brief_id)
    if series is not None and series.version != brief.series_version:
        _take_over(series, brief)


async def stop(session: AsyncSession, series: CallBrief, *, now: datetime) -> None:
    """The series is paused: nothing that has not reached SIP goes on, retries included."""
    for brief in await _unfinished(session, series):
        states, _ = await _attempts(session, brief)
        if brief.status == BriefStatus.SCHEDULED or (
            brief.status == BriefStatus.DIALING and states[:1] and states[0] in _BEFORE_SIP
        ):
            await _cancel(session, brief, PAUSED, now=now)


async def _drop(session: AsyncSession, series: CallBrief, brief: CallBrief, *, now: datetime) -> None:
    await _cancel(session, brief, CHANGED, now=now)
    when = f"{brief.run_at.astimezone(ZoneInfo(_tz(series))):%d %b, %H:%M}"
    await tell_owner(
        session, brief, "A planned call was dropped",
        f"The call to {brief.target_name or brief.target_phone} on {when} will not be made: "
        "the schedule you changed has no call on that day any more.", now=now,
    )


async def tell_owner(session: AsyncSession, brief: CallBrief, title: str, body: str, *, now: datetime) -> None:
    await emit(
        session, EventType.NOTIFICATION_CREATED, subject_type="brief", subject_id=brief.id,
        payload={"title": title, "body": body, "channels": ["telegram", "email", "dashboard"]}, occurred_at=now,
    )


async def _cancel(session: AsyncSession, brief: CallBrief, reason: str, *, now: datetime) -> None:
    brief.status = next_brief_status(brief.status, BriefEvent.CANCEL)
    brief.cancelled_at = brief.completed_at = now
    brief.next_attempt_at, brief.failure_reason = None, reason
    # Frees the time, should the series be resumed before it.
    brief.idempotency_key = f"{brief.idempotency_key}:{brief.id}"
    await settle.announce(session, EventType.BRIEF_CANCELLED, brief, now=now)


async def _unfinished(session: AsyncSession, series: CallBrief) -> list[CallBrief]:
    """Locked one by one, so each as the dialer left it."""
    live = (BriefStatus.SCHEDULED, BriefStatus.DIALING, BriefStatus.IN_PROGRESS)
    found = await session.execute(
        select(CallBrief.id).where(_of(series), CallBrief.status.in_(live)).order_by(CallBrief.id)
    )
    briefs = [await get_scoped(session, CallBrief, id, for_update=True) for id in found.scalars().all()]
    return [brief for brief in briefs if brief is not None and brief.status in live]


async def _attempts(session: AsyncSession, brief: CallBrief) -> tuple[list[str], bool]:
    """The states of the attempts, the latest first, and whether one may have rung.
    They cannot change while we hold the brief."""
    found = (
        await session.execute(
            select(BriefAttempt.state, _rang())
            .where(BriefAttempt.brief_id == brief.id)
            .order_by(BriefAttempt.attempt_no.desc())
        )
    ).all()
    return [state for state, _ in found], any(rang for _, rang in found)


# --------------------------------------------------------------------------- #
#  Times
# --------------------------------------------------------------------------- #


def _tz(series: CallBrief) -> str:
    return settle.schedule_of(series).timezone


def _start(series: CallBrief) -> datetime:
    return series.run_at or series.created_at


def _day(series: CallBrief, at: datetime) -> date:
    return at.astimezone(ZoneInfo(_tz(series))).date()


def _on(series: CallBrief, day: date, start: datetime) -> list[datetime]:
    """The times a rule that begins at ``start`` gives on one day."""
    tz = _tz(series)
    midnight = datetime.combine(day, time.min, ZoneInfo(tz))
    times = occurrences_after(
        series.recurrence or "", start=start, tz=tz, after=midnight - timedelta(seconds=1),
        until=datetime.combine(day, time.max, ZoneInfo(tz)),
    )
    return [at for at in times if _day(series, at) == day]


def _gives(series: CallBrief, at: datetime) -> bool:
    return at in _on(series, _day(series, at), _start(series))


def _time_on_day_of(series: CallBrief, planned: datetime, now: datetime) -> datetime | None:
    """Where the call planned for ``planned`` belongs under the rule as it is now: at
    the rule's time on that day; where it was if that has passed; None if the rule
    has nothing on that day."""
    day, start = _day(series, planned), _start(series)
    times = _on(series, day, start)
    if not times and _day(series, start) - day == timedelta(days=1):
        # "From tomorrow at 6", said after 6: today's call stays as well.
        earlier = datetime.combine(day, start.astimezone(ZoneInfo(_tz(series))).timetz())
        return planned if any(at <= now for at in _on(series, day, earlier)) else None
    times = [at for at in times if not settle.has_lapsed(series, at)]
    if not times:
        return None
    if planned in times:
        return planned
    return next((at for at in times if at > now), planned)


__all__ = [
    "Before", "JUST_NOW", "SLACK", "arm", "catch_up", "coming", "key_prefix", "make", "next_time", "revise", "stop",
    "tell_owner",
]
