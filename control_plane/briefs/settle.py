"""What becomes of a brief (ARCHITECTURE §4.1, §5.4, §5.5).

Everything here runs in the caller's transaction with the rows locked in the
order of :mod:`control_plane.briefs.lifecycle`: call, attempt, brief.

Only the latest attempt of a brief decides. A report about it may still arrive
after a retry was scheduled: then an answer, or a refusal, stops the retry.
"""

from __future__ import annotations

import itertools
import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import BriefAttempt, Call, CallBrief
from control_plane.events.outbox import emit
from control_plane.events.types import EventType
from core.briefs.contract import (
    LAUNCHED,
    PERSONAL_KINDS,
    AttemptState,
    BriefEvent,
    BriefSchedule,
    BriefStatus,
    RetryOn,
    RetryPolicy,
    default_retry_policy,
    next_brief_status,
    should_retry,
)
from core.briefs.outcome import CONGESTION_CODES
from core.briefs.schedule import into_window, next_occurrence, parse_window, retry_delay
from core.config.enums import AnalysisStatus, CallOutcome, CallStatus
from core.config.settings import get_settings

logger = logging.getLogger(__name__)

#: ``calls.ended_reason``: the phone may have rung and nobody knows what happened.
UNKNOWN_OUTCOME = "unknown_outcome"
#: The compliance gate refused the dial.
BLOCKED = "blocked"

#: Attempts that never reached the phone do not count as attempts. This many of
#: them mean that something is broken.
MAX_ABANDONED = 5
ABANDONED_RETRY_S = 15.0


#: What the worker cannot tell apart without the SIP code: a busy line from a
#: refusal, and a carrier without a free channel from any other failure.
UNSURE = (CallStatus.DECLINED, CallStatus.FAILED)
#: How late a wake-up may still ring (§5.3).
PERSONAL_GRACE_S = 15 * 60.0
#: A refusal for lack of channels comes at once. After this long the phone may
#: have rung, whatever the code says, and then it is not rung again.
REFUSED_WITHIN_S = 5.0
CONGESTED_RETRY_S, CONGESTED_RETRY_MAX_S = 15.0, 120.0


async def announce(
    session: AsyncSession, type: EventType, brief: CallBrief, *, now: datetime, **payload: Any
) -> None:
    """Tell the owner, in this transaction. Everything the scheduler, the cancel and
    the retry rules have to say about a brief goes through here, once.

    TEMPORARY(F5): with feat/f5-briefs-events the body becomes
    ``completion.closed(session, brief, now=now)`` for a brief that has failed or
    was cancelled, and ``completion.emit_for(...)`` for the other events.
    """
    facts = {"brief_id": brief.id, "kind": brief.kind, "status": str(brief.status), **payload}
    try:
        await emit(session, type, subject_type="brief", subject_id=brief.id, payload=facts)
    except NotImplementedError:
        # TEMPORARY(F5): the outbox does not exist yet.
        logger.info("event %s at %s: %s", type, now.isoformat(), facts)


def _move(brief: CallBrief, event: BriefEvent, target: BriefStatus | None = None) -> None:
    brief.status = next_brief_status(brief.status, event, target)


def schedule_of(brief: CallBrief) -> BriefSchedule:
    """The schedule in the spec. Rows from before briefs may have none."""
    return BriefSchedule.model_validate(
        {"timezone": brief.tz or get_settings().default_timezone, **((brief.spec or {}).get("schedule") or {})}
    )


def retry_policy(brief: CallBrief) -> RetryPolicy:
    policy = schedule_of(brief).retries
    if brief.kind in PERSONAL_KINDS and policy.only_if == RetryPolicy().only_if:
        # Nobody chose: ringing yourself twice beats a missed alarm (§5.3).
        policy = policy.model_copy(update={"only_if": default_retry_policy(brief.kind).only_if})
    return policy.model_copy(update={"max": brief.retry_max})


def is_personal(brief: CallBrief) -> bool:
    return brief.requested_purpose == "personal_self"


def in_hours(brief: CallBrief, at: datetime) -> datetime:
    """``at`` moved into the brief's own window and, for other people, calling hours.

    The gate has the last word when the time comes. This only avoids asking it
    in the middle of the night.
    """
    schedule = schedule_of(brief)
    for _ in range(3):  # two windows in two zones may push each other along
        before = at
        if schedule.window is not None:
            at = into_window(at, schedule.window.start, schedule.window.end, schedule.timezone)
        if not is_personal(brief):
            zone = brief.target_timezone or schedule.timezone
            at = into_window(at, *parse_window(get_settings().calling_window), zone)
        if at == before:
            break
    return at


def has_lapsed(brief: CallBrief, at: datetime) -> bool:
    return brief.expires_at is not None and at > brief.expires_at


# --------------------------------------------------------------------------- #
#  Moves
# --------------------------------------------------------------------------- #


async def schedule(session: AsyncSession, brief: CallBrief, *, now: datetime) -> None:
    """``draft`` to ``scheduled``: due at ``run_at``, or now. Also arms a series.

    Raises ValueError for a recurrence that cannot be read.
    """
    if brief.is_series:
        brief.run_at = brief.run_at or now
        first = next_occurrence(
            brief.recurrence or "",
            start=brief.run_at,
            tz=schedule_of(brief).timezone,
            after=now - timedelta(minutes=2),
        )
        if first is None:
            raise ValueError("the recurrence has no occurrence")
        brief.next_attempt_at = first
    else:
        brief.next_attempt_at = brief.run_at or now
    _move(brief, BriefEvent.SCHEDULE)
    brief.deferred_since = brief.failing_since = None


async def fail(
    session: AsyncSession,
    brief: CallBrief,
    reason: str,
    *,
    now: datetime,
    event: BriefEvent = BriefEvent.EXHAUSTED,
) -> None:
    _move(brief, event, BriefStatus.FAILED)
    brief.failure_reason = reason[:64]
    brief.completed_at = now
    brief.next_attempt_at = None
    logger.warning("brief %s (%s) failed: %s", brief.id, brief.kind, brief.failure_reason)
    await announce(
        session,
        EventType.BRIEF_FAILED,
        brief,
        now=now,
        reason=brief.failure_reason,
        run_at=brief.run_at.isoformat() if brief.run_at else None,
    )


async def _again(session: AsyncSession, brief: CallBrief, at: datetime, *, now: datetime) -> None:
    at = in_hours(brief, at)
    if has_lapsed(brief, at):
        if brief.status == BriefStatus.IN_PROGRESS:
            _done(brief, now)  # they did pick up
        else:
            await fail(session, brief, "EXPIRED", now=now)
        return
    _move(brief, BriefEvent.RETRY)
    brief.next_attempt_at, brief.deferred_since, brief.failing_since = at, None, None
    logger.info("brief %s: next attempt at %s", brief.id, at.isoformat())
    await announce(session, EventType.BRIEF_SCHEDULED, brief, now=now, next_attempt_at=at.isoformat())


def _done(brief: CallBrief, at: datetime | None) -> None:
    """``brief.completed`` is the analysis's to send: it knows whether the goal was met."""
    _move(brief, BriefEvent.ENDED, BriefStatus.DONE)
    brief.completed_at = at
    brief.next_attempt_at = None


# --------------------------------------------------------------------------- #
#  After an attempt
# --------------------------------------------------------------------------- #


def _heard(call: Call) -> bool:
    """Whether the callee said anything."""
    return any(
        entry.get("speaker") == "user" and (entry.get("text") or "").strip()
        for entry in call.transcript or []
        if isinstance(entry, dict)
    )


async def is_latest(session: AsyncSession, brief: CallBrief, attempt: BriefAttempt | None) -> bool:
    latest = (
        await session.execute(
            select(func.max(BriefAttempt.attempt_no)).where(BriefAttempt.brief_id == brief.id)
        )
    ).scalar_one()
    # Without one: a launched call that was never dialled, or a brief from before
    # attempts were made for them.
    return latest is None if attempt is None else attempt.attempt_no == latest


async def settle(
    session: AsyncSession,
    call: Call,
    attempt: BriefAttempt | None,
    brief: CallBrief | None,
    *,
    answered: bool,
    now: datetime,
) -> None:
    """Decide what happens to the brief of a call that has ended. Safe to repeat."""
    if brief is None or call.ended_at is None:
        return
    status = BriefStatus(brief.status)
    if status.is_terminal:
        if status == BriefStatus.CANCELLED:
            brief.completed_at = brief.completed_at or call.ended_at
        return
    if not await is_latest(session, brief, attempt):
        return
    if call.status == CallStatus.CANCELED:
        _move(brief, BriefEvent.CANCEL)
        brief.cancelled_at = brief.cancelled_at or call.ended_at
        brief.completed_at = call.ended_at
        brief.next_attempt_at = None
        await announce(session, EventType.BRIEF_CANCELLED, brief, now=now, reason=call.ended_reason)
    elif answered and not (call.answered_at is None and not _heard(call)):
        await _after_answer(session, call, attempt, brief, now)
    else:
        await _after_no_answer(session, call, attempt, brief, now)


async def _after_answer(
    session: AsyncSession, call: Call, attempt: BriefAttempt | None, brief: CallBrief, now: datetime
) -> None:
    if brief.status != BriefStatus.IN_PROGRESS:
        _move(brief, BriefEvent.ANSWERED)
        brief.next_attempt_at = None
    if attempt is None or brief.created_by == LAUNCHED:
        return _done(brief, call.ended_at)

    policy = retry_policy(brief)
    if "answered" not in schedule_of(brief).stop_conditions:
        outcome: RetryOn | None = None
        if not _heard(call):
            outcome = "no_response"
        elif "voicemail" in policy.only_if:
            if call.analysis_status == AnalysisStatus.PENDING:
                return None  # only the analysis can tell; it calls settle_analysed()
            outcome = "voicemail" if call.outcome == CallOutcome.VOICEMAIL else None
        if outcome and should_retry(outcome, policy, brief.attempts_made):
            return await _again(session, brief, now + retry_delay(policy, brief.attempts_made), now=now)
    _done(brief, call.ended_at)


async def _after_no_answer(
    session: AsyncSession, call: Call, attempt: BriefAttempt | None, brief: CallBrief, now: datetime
) -> None:
    reason = (call.ended_reason or str(call.status)).upper()
    if not reason.replace("_", "").isalnum():
        reason = "NOT_DIALLED"  # an error message; it is in ``calls.error``
    if attempt is None or brief.created_by == LAUNCHED:
        return await fail(session, brief, reason, now=call.ended_at, event=_lost(brief))

    if attempt.state == AttemptState.ABANDONED:
        if brief.status != BriefStatus.DIALING:
            return None
        if call.ended_reason == BLOCKED:
            return await fail(session, brief, reason, now=now)
        # The phone did not ring, so this was not an attempt.
        brief.attempts_made = max(brief.attempts_made - 1, 0)
        abandoned = (
            await session.execute(
                select(func.count(BriefAttempt.id)).where(
                    BriefAttempt.brief_id == brief.id, BriefAttempt.state == AttemptState.ABANDONED
                )
            )
        ).scalar_one()
        if abandoned >= MAX_ABANDONED:
            return await fail(session, brief, reason, now=now)
        delay = timedelta(seconds=ABANDONED_RETRY_S * 2 ** (abandoned - 1))
        return await _again(session, brief, now + delay, now=now)

    if (
        (call.status == CallStatus.DECLINED or (call.status in UNSURE and brief.kind in PERSONAL_KINDS))
        and call.sip_status_code is None
        and attempt.lease_until is not None
        and attempt.lease_until > now
        and brief.status == BriefStatus.DIALING
    ):
        return None  # the dialer that waits for the code is alive

    if brief.kind in PERSONAL_KINDS and brief.status == BriefStatus.DIALING and _refused(attempt):
        if await _when_lines_free(session, brief, now):
            return None
        reason = "LINES_BUSY"

    if call.ended_reason == UNKNOWN_OUTCOME:
        outcome: RetryOn | None = "unknown"
    else:
        outcome = {
            CallStatus.BUSY: "busy", CallStatus.NO_ANSWER: "no_answer", CallStatus.FAILED: "failed",
            CallStatus.COMPLETED: "no_answer",  # the engine gave up before anybody picked up
        }.get(CallStatus(call.status))
    policy = retry_policy(brief)
    if outcome and should_retry(outcome, policy, brief.attempts_made):
        if brief.status == BriefStatus.DIALING:
            await _again(session, brief, now + retry_delay(policy, brief.attempts_made), now=now)
        return None  # scheduled already
    if outcome and outcome in policy.only_if:
        reason = "MAX_ATTEMPTS"
    await fail(session, brief, reason, now=now, event=_lost(brief))


def _refused(attempt: BriefAttempt) -> bool:
    """Whether the carrier had no channel for it, before any phone rang."""
    return (
        attempt.sip_status_code in CONGESTION_CODES
        and attempt.sip_requested_at is not None
        and attempt.ended_at is not None
        and attempt.ended_at - attempt.sip_requested_at <= timedelta(seconds=REFUSED_WITHIN_S)
    )


async def _when_lines_free(session: AsyncSession, brief: CallBrief, now: datetime) -> bool:
    """Try a refused wake-up again soon. False once its time has passed."""
    attempts = await session.execute(
        select(BriefAttempt).where(BriefAttempt.brief_id == brief.id).order_by(BriefAttempt.attempt_no.desc())
    )
    refused = list(itertools.takewhile(_refused, attempts.scalars()))
    since = refused[-1].sip_requested_at
    assert since is not None
    again = now + timedelta(
        seconds=min(CONGESTED_RETRY_S * 2 ** (len(refused) - 1), CONGESTED_RETRY_MAX_S)
    )
    if again - since > timedelta(seconds=PERSONAL_GRACE_S):
        return False
    brief.attempts_made = max(brief.attempts_made - 1, 0)  # nothing rang
    await _again(session, brief, again, now=now)
    if brief.status == BriefStatus.SCHEDULED:
        brief.deferred_since = since
    return True


def _lost(brief: CallBrief) -> BriefEvent:
    scheduled = brief.status == BriefStatus.SCHEDULED
    return BriefEvent.NOT_ANSWERED if scheduled else BriefEvent.EXHAUSTED


__all__ = [
    "BLOCKED",
    "UNKNOWN_OUTCOME",
    "announce",
    "fail",
    "has_lapsed",
    "in_hours",
    "is_latest",
    "is_personal",
    "retry_policy",
    "schedule",
    "schedule_of",
    "settle",
]
