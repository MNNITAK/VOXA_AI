"""The calls already made for a series, when the series changes (ARCHITECTURE §5.5).

The scheduler makes an occurrence some minutes ahead, as a brief of its own. An
edit, a pause or a cancel of the series has to reach it: otherwise the old number
rings at the old time. Once the phone may be ringing, the call goes on.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs import settle
from control_plane.db.models import BriefAttempt, CallBrief
from control_plane.events.types import EventType
from control_plane.tenancy.queries import get_scoped
from core.briefs.contract import AttemptState, BriefEvent, BriefStatus, next_brief_status
from core.briefs.schedule import next_occurrence

#: What an occurrence takes over from its series.
_COPIED = (
    "workspace_id", "user_id", "created_by", "kind", "preset", "requested_purpose", "self_demo",
    "campaign_id", "agent_id", "contact_id", "lead_id", "target_phone", "target_name",
    "target_language", "target_timezone", "tz", "retry_max", "priority",
)
_BEFORE_SIP = (AttemptState.CLAIMED, AttemptState.DISPATCHING, AttemptState.DISPATCHED)


def key_prefix(series_id: str) -> str:
    return f"occ:{series_id}:"


def values_for(series: CallBrief, at: datetime) -> dict[str, Any]:
    """The columns of the occurrence at ``at``."""
    spec = dict(series.spec or {})
    spec["schedule"] = {
        **(spec.get("schedule") or {}), "run_at": at.isoformat(), "recurrence": None, "expires_at": None,
    }
    spec["parent_brief_id"] = series.id
    spec["idempotency_key"] = None
    return {**{name: getattr(series, name) for name in _COPIED}, "spec": spec}


async def revise(session: AsyncSession, series: CallBrief, *, now: datetime, reason: str, keep: bool) -> None:
    """Bring the occurrences that do not ring yet in line with ``series``, whose row
    must be locked.

    ``keep``: those whose time is still one of the series' take over its new
    contents. All others are cancelled, and the scheduler makes what is missing.

    Only the occurrence's own row is locked. Every step of a dial needs that lock
    and checks the status, so a dialer that has just claimed it stops, deletes its
    room and closes the attempt. Taking the call's row here as well could
    deadlock with it.
    """
    waiting = await session.execute(
        select(CallBrief.id)
        .where(
            CallBrief.parent_brief_id == series.id,
            CallBrief.idempotency_key.like(f"{key_prefix(series.id)}%"),
            CallBrief.status.in_((BriefStatus.SCHEDULED, BriefStatus.DIALING)),
        )
        .order_by(CallBrief.id)
    )
    for brief_id in waiting.scalars().all():
        brief = await get_scoped(session, CallBrief, brief_id, for_update=True)
        if brief is None:
            continue
        if brief.status == BriefStatus.SCHEDULED:
            if keep and _still_planned(series, brief.run_at):
                for name, value in values_for(series, brief.run_at).items():
                    setattr(brief, name, value)
                continue
        elif brief.status != BriefStatus.DIALING or not await _before_sip(session, brief):
            continue
        brief.status = next_brief_status(brief.status, BriefEvent.CANCEL)
        brief.cancelled_at = brief.completed_at = now
        brief.next_attempt_at, brief.failure_reason = None, reason
        # Frees the time, should the series still, or again, have a call then.
        brief.idempotency_key = f"{brief.idempotency_key}:{brief.id}"
        series.next_attempt_at = None
        await settle.announce(session, EventType.BRIEF_CANCELLED, brief, now=now)


def _still_planned(series: CallBrief, at: datetime | None) -> bool:
    if at is None or settle.has_lapsed(series, at):
        return False
    try:
        return at == next_occurrence(
            series.recurrence or "", start=series.run_at or series.created_at,
            tz=settle.schedule_of(series).timezone, after=at - timedelta(seconds=1),
        )
    except (ValueError, TypeError, ArithmeticError):
        return False  # the scheduler fails the series


async def _before_sip(session: AsyncSession, brief: CallBrief) -> bool:
    """Whether the phone certainly does not ring. The state cannot move while we hold
    the brief."""
    state = await session.execute(
        select(BriefAttempt.state)
        .where(BriefAttempt.brief_id == brief.id)
        .order_by(BriefAttempt.attempt_no.desc())
        .limit(1)
    )
    return state.scalar_one_or_none() in _BEFORE_SIP


__all__ = ["key_prefix", "revise", "values_for"]
