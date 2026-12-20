"""Cancelling a brief, whatever it is doing (ARCHITECTURE §5.4).

The cancel is stored first. A dialer between two steps sees it and stops, and a
ringing one hangs up within a second; deleting the room ends a call that was
answered. So no path needs to know exactly where the dial is.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs import lifecycle, settle
from control_plane.db.models import Call, CallBrief, Contact
from control_plane.events.types import EventType
from control_plane.services.telephony import build_room_name, telephony
from control_plane.tenancy.queries import require_scoped
from core.briefs.contract import (
    TERMINAL_BRIEF_STATUSES,
    AttemptState,
    BriefEvent,
    BriefStatus,
    next_brief_status,
)
from core.config.enums import CallStatus, FinalSource


async def cancel_brief(
    session: AsyncSession, brief_id: str, *, now: datetime, reason: str = "cancelled"
) -> list[str]:
    """Cancel in ``session``'s transaction. Returns the rooms to delete **after the commit**.

    A brief that has ended stays as it is. One that was cancelled before answers
    the rooms that are still open, should deleting them have failed. Cancelling a
    series cancels the occurrences that have not ended. Raises ``NotFound``.
    """
    live = (
        await session.execute(
            select(Call.id).where(Call.brief_id == brief_id, Call.final_source == FinalSource.NONE)
        )
    ).scalars().all()
    locked = [await lifecycle.lock_call(session, call_id) for call_id in live]
    brief = await require_scoped(session, CallBrief, brief_id, for_update=True)
    if brief.status == BriefStatus.CANCELLED:
        return await _open_rooms(session, brief_id)
    if BriefStatus(brief.status) in TERMINAL_BRIEF_STATUSES:
        return []
    brief.status = next_brief_status(brief.status, BriefEvent.CANCEL)
    brief.cancelled_at = brief.completed_at = now
    brief.next_attempt_at = None
    await settle.announce(session, EventType.BRIEF_CANCELLED, brief, now=now)

    rooms: list[str] = []
    for call, attempt, _ in locked:
        if call is None or call.final_source != FinalSource.NONE:
            continue
        waiting = call.status in (CallStatus.QUEUED, CallStatus.SCHEDULED)
        claimed = attempt is not None and attempt.state == AttemptState.CLAIMED
        call.status = CallStatus.CANCELED
        call.ended_reason = reason
        if claimed:
            # The permit is not used yet, and now cannot be.
            attempt.state, attempt.error = AttemptState.ABANDONED, reason
            attempt.ended_at = now
        if waiting or claimed:
            await lifecycle.finalise(
                session, call.id, source=FinalSource.RECONCILED, status=CallStatus.CANCELED, now=now
            )
        else:
            rooms.append(call.room_name or build_room_name(call.id))
    await session.flush()
    # A dialer may have claimed the brief just before we locked it.
    missed = (
        await session.execute(
            select(Call).where(
                Call.brief_id == brief_id, Call.final_source == FinalSource.NONE, Call.id.not_in(live)
            )
        )
    ).scalars()
    rooms += [build_room_name(call.id) for call in missed]

    if brief.is_series:
        children = await session.execute(
            select(CallBrief.id).where(
                CallBrief.parent_brief_id == brief.id,
                CallBrief.idempotency_key.like(f"occ:{brief.id}:%"),
                CallBrief.status.not_in(tuple(TERMINAL_BRIEF_STATUSES)),
            )
        )
        for child in children.scalars().all():
            rooms += await cancel_brief(session, child, now=now, reason=reason)
    return rooms


async def cancel_waiting(session: AsyncSession, contact: Contact, *, now: datetime) -> list[str]:
    """Cancel every brief that would still ring ``contact``, by id or by number; not the
    user's own wake-ups, should it be their phone. A conversation goes on, but is not
    followed by a retry. Returns the rooms to delete after the commit."""
    found = await session.execute(
        select(CallBrief.id, CallBrief.status)
        .where(
            or_(CallBrief.contact_id == contact.id, CallBrief.target_phone == contact.phone_number),
            CallBrief.requested_purpose.is_distinct_from("personal_self"),
            CallBrief.status.in_((BriefStatus.SCHEDULED, BriefStatus.DIALING, BriefStatus.IN_PROGRESS)),
        )
        .order_by(CallBrief.id)
    )
    rooms: list[str] = []
    for brief_id, status in found.all():
        if status == BriefStatus.IN_PROGRESS:
            brief = await require_scoped(session, CallBrief, brief_id, for_update=True)
            brief.retry_max = 0
        else:
            rooms += await cancel_brief(session, brief_id, now=now, reason="contact_deleted")
    return rooms


async def _open_rooms(session: AsyncSession, brief_id: str) -> list[str]:
    """Of the calls of a cancelled brief, or series, that nobody has reported the end of."""
    calls = await session.execute(
        select(Call)
        .join(CallBrief, CallBrief.id == Call.brief_id)
        .where(
            or_(CallBrief.id == brief_id, CallBrief.parent_brief_id == brief_id),
            CallBrief.status == BriefStatus.CANCELLED,
            Call.status == CallStatus.CANCELED,
            Call.final_source == FinalSource.NONE,
        )
    )
    return [call.room_name or build_room_name(call.id) for call in calls.scalars()]


async def cancel_and_hang_up(
    session: AsyncSession, brief_id: str, *, now: datetime, reason: str = "cancelled"
) -> bool:
    """:func:`cancel_brief` for a route. Commits, then ends the live call.

    False: a room could not be deleted, so somebody may still be talking. The
    reconciler tries again every 30 s, and so does cancelling once more.
    """
    rooms = await cancel_brief(session, brief_id, now=now, reason=reason)
    await session.commit()
    return all([await telephony.hangup(room) for room in rooms])


__all__ = ["cancel_and_hang_up", "cancel_brief", "cancel_waiting"]
