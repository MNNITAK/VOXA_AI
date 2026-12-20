"""What happens when a brief is over: its result, its events, its ``on_complete``.

Called by ``briefs.settle``, with the row locked: :func:`closed` through its
``announce()`` by whoever gives a brief a terminal status, and
:func:`record_result` when its last call ends or is analysed.

``done`` is reached before the call has been analysed. ``brief.completed`` waits
for that (:func:`record_result`), so that it carries the result.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs.evaluate import AUTHORITY, PRICE_LIMIT, evaluate, load_spec
from control_plane.db.models import BriefAttempt, Call, CallBrief, Event
from control_plane.events.outbox import emit
from control_plane.events.types import EventType
from control_plane.jobs import enqueue
from core.briefs.contract import BriefStatus

ON_COMPLETE_JOB = "brief.on_complete"

#: Actions that make sense for a call that never happened.
_ON_FAILURE = frozenset({"notify_owner", "send_webhook"})


_WARNINGS = {
    PRICE_LIMIT: ("A call went past your price limit", "ended with a price beyond the limit you set"),
    AUTHORITY: ("An agent promised more than you allowed", "ended with a promise you had not allowed"),
}


def payload(brief: CallBrief, **more: Any) -> dict[str, Any]:
    """The facts every ``brief.*`` event carries."""
    return {
        "brief_id": brief.id,
        "kind": brief.kind,
        "preset": brief.preset,
        "status": str(brief.status),
        "target_phone": brief.target_phone,
        "target_name": brief.target_name,
        "contact_id": brief.contact_id,
        "campaign_id": brief.campaign_id,
        "run_at": brief.run_at.isoformat() if brief.run_at else None,
        "attempts_made": brief.attempts_made or 0,
        **more,
    }


async def emit_for(
    session: AsyncSession, type: EventType, brief: CallBrief, *, now: datetime, **more: Any
) -> Event:
    return await emit(
        session, type, subject_type="brief", subject_id=brief.id, payload=payload(brief, **more),
        occurred_at=now,
    )


async def closed(session: AsyncSession, brief: CallBrief, *, now: datetime) -> None:
    """The brief has just become terminal. Call once, with ``failure_reason`` set if it failed."""
    if brief.status == BriefStatus.CANCELLED:
        await emit_for(session, EventType.BRIEF_CANCELLED, brief, now=now)
    elif brief.status == BriefStatus.FAILED:
        await emit_for(session, EventType.BRIEF_FAILED, brief, now=now, failure_reason=brief.failure_reason)
        await _queue_actions(session, brief, now=now)


async def tell_not_awake(session: AsyncSession, brief: CallBrief, *, now: datetime) -> None:
    """The last call of a wake-up was picked up and nobody answered it."""
    await emit(
        session,
        EventType.NOTIFICATION_CREATED,
        subject_type="brief",
        subject_id=brief.id,
        payload={
            "title": "You may have slept through your wake-up call",
            "body": "Your phone was picked up, but nobody answered clearly. There are no more calls for this one.",
            "channels": ["telegram", "email", "dashboard"],
        },
        occurred_at=now,
    )


async def record_result(session: AsyncSession, call: Call, brief: CallBrief | None, *, now: datetime) -> None:
    """Evaluate a finished brief once its call's analysis is over, however that went.

    A call analysed again (a better report came in) gets its result rewritten.
    The event and the actions happen once.
    """
    if brief is None or brief.status != BriefStatus.DONE or not await _spoke_last(session, call, brief):
        return
    first = brief.result is None
    result = evaluate(load_spec(brief), call, now=now)
    brief.result = result.model_dump(mode="json")
    brief.outcome = str(result.outcome)
    if not first:
        return
    await emit_for(session, EventType.BRIEF_COMPLETED, brief, now=now, call_id=call.id, result=brief.result)
    if result.violations:
        title, what = _WARNINGS[PRICE_LIMIT if PRICE_LIMIT in result.violations else AUTHORITY]
        await emit(
            session,
            EventType.NOTIFICATION_CREATED,
            subject_type="brief",
            subject_id=brief.id,
            payload={
                "title": title,
                "body": f"The call to {brief.target_name or brief.target_phone} {what}. "
                "Read the transcript before you confirm anything.",
                "channels": ["telegram", "email", "dashboard"],
            },
            occurred_at=now,
        )
    await _queue_actions(session, brief, now=now)


async def _spoke_last(session: AsyncSession, call: Call, brief: CallBrief) -> bool:
    """Whether this is the call that finished the brief. The analysis of an earlier
    attempt may come in after it."""
    last = await session.execute(
        select(BriefAttempt.id)
        .where(BriefAttempt.brief_id == brief.id)
        .order_by(BriefAttempt.attempt_no.desc())
        .limit(1)
    )
    return last.scalar_one_or_none() == call.attempt_id


async def _queue_actions(session: AsyncSession, brief: CallBrief, *, now: datetime) -> None:
    spec = load_spec(brief)
    for index, action in enumerate(spec.on_complete if spec else ()):
        if brief.status == BriefStatus.DONE or action.type in _ON_FAILURE:
            await enqueue(
                session,
                ON_COMPLETE_JOB,
                {"brief_id": brief.id, "index": index},
                key=f"oc:{brief.id}:{index}",
                run_at=now,
            )
