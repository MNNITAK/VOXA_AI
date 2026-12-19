"""What happens when a brief is over: its result, its events, its ``on_complete``.

Whoever gives a brief a terminal status calls :func:`closed` in the same
transaction, with the row locked: the lifecycle of a call, a cancel, and the
scheduler when it gives a brief up without a call (missed, blocked, out of
attempts).

``done`` is reached before the call has been analysed. ``brief.completed`` waits
for that (:func:`record_result`), so that it carries the result.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs.evaluate import PRICE_LIMIT, evaluate, load_spec
from control_plane.db.models import Call, CallBrief, Event
from control_plane.events.outbox import emit
from control_plane.events.types import EventType
from control_plane.jobs import enqueue
from core.briefs.contract import BriefStatus

ON_COMPLETE_JOB = "brief.on_complete"

#: Actions that make sense for a call that never happened.
_ON_FAILURE = frozenset({"notify_owner", "send_webhook"})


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


async def record_result(session: AsyncSession, call: Call, brief: CallBrief | None, *, now: datetime) -> None:
    """Evaluate a finished brief once its call's analysis is over, however that went.

    A call analysed again (a better report came in) gets its result rewritten.
    The event and the actions happen once.
    """
    if brief is None or brief.status != BriefStatus.DONE:
        return
    first = brief.result is None
    result = evaluate(load_spec(brief), call, now=now)
    brief.result = result.model_dump(mode="json")
    brief.outcome = str(result.outcome)
    if not first:
        return
    await emit_for(session, EventType.BRIEF_COMPLETED, brief, now=now, call_id=call.id, result=brief.result)
    if PRICE_LIMIT in result.violations:
        await emit(
            session,
            EventType.NOTIFICATION_CREATED,
            subject_type="brief",
            subject_id=brief.id,
            payload={
                "title": "A call went past your price limit",
                "body": f"The call to {brief.target_name or brief.target_phone} ended with a price beyond "
                "the limit you set. Read the transcript before you confirm anything.",
                "channels": ["telegram", "email", "dashboard"],
            },
            occurred_at=now,
        )
    await _queue_actions(session, brief, now=now)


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
