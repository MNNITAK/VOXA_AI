"""What becomes of a brief (ARCHITECTURE §4.1, §5.4, §5.5).

Everything here runs in the caller's transaction with the rows locked in the
order of :mod:`control_plane.briefs.lifecycle`: call, attempt, brief.

Only the latest attempt of a brief decides. A report about it may still arrive
after a retry was scheduled: then an answer, or a refusal, stops the retry.
"""

from __future__ import annotations

import itertools
import logging
import random
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs import completion
from control_plane.briefs.evaluate import REMINDER_ANSWER, is_awake
from control_plane.db.models import BriefAttempt, Call, CallBrief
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
from core.briefs.schedule import into_window, parse_window, retry_delay
from core.config.enums import AnalysisStatus, CallOutcome, CallStatus
from core.config.settings import get_settings

logger = logging.getLogger(__name__)

#: ``calls.ended_reason``: the phone may have rung and nobody knows what happened.
UNKNOWN_OUTCOME = "unknown_outcome"
#: The compliance gate refused the dial.
BLOCKED = "blocked"

#: A wake-up whose last call was picked up, but not answered. The brief is ``done``.
NOT_AWAKE = "NOT_AWAKE"

#: Attempts that never reached the phone do not count as attempts. This many of
#: them mean that something is broken.
MAX_ABANDONED = 5
ABANDONED_RETRY_S = 15.0


#: What the worker cannot tell apart without the SIP code: a busy line from a
#: refusal, and a carrier without a free channel from any other failure.
UNSURE = (CallStatus.DECLINED, CallStatus.FAILED)
#: How late a wake-up may still ring (§5.3).
PERSONAL_GRACE_S = 15 * 60.0
#: No phone rings for longer than this (the dial gives up sooner).
RINGS_S = 60.0
#: A refusal for lack of channels comes at once. After this long the phone may
#: have rung, whatever the code says, and then it is not rung again.
REFUSED_WITHIN_S = 5.0
CONGESTED_RETRY_S, CONGESTED_RETRY_MAX_S = 15.0, 120.0
#: Wake-ups refused together must not all come back together.
JITTER = 0.4


async def announce(
    session: AsyncSession, type: EventType, brief: CallBrief, *, now: datetime, **payload: Any
) -> None:
    """Tell the owner, in this transaction. Everything the scheduler, the cancel and
    the retry rules have to say about a brief goes through here, once."""
    if type in (EventType.BRIEF_FAILED, EventType.BRIEF_CANCELLED):
        await completion.closed(session, brief, now=now)
    else:
        await completion.emit_for(session, type, brief, now=now, **payload)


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
        default = default_retry_policy(brief.kind)
        policy = policy.model_copy(update={"only_if": default.only_if})
        if policy.backoff_s == RetryPolicy().backoff_s:  # its first step alone is the whole grace
            policy = policy.model_copy(update={"backoff_s": default.backoff_s})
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


def next_day(brief: CallBrief, at: datetime) -> datetime:
    """When a call goes on that a daily limit stopped, the limits starting again ``at``
    midnight. Without hours of its own it keeps to calling hours, on any phone."""
    schedule = schedule_of(brief)
    if schedule.window is None:
        at = into_window(
            at, *parse_window(get_settings().calling_window), brief.target_timezone or schedule.timezone
        )
    return in_hours(brief, at)


def has_lapsed(brief: CallBrief, at: datetime) -> bool:
    return brief.expires_at is not None and at > brief.expires_at


# --------------------------------------------------------------------------- #
#  Moves
# --------------------------------------------------------------------------- #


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
    await announce(session, EventType.BRIEF_FAILED, brief, now=now)


async def _again(
    session: AsyncSession, brief: CallBrief, at: datetime, *, now: datetime, since: datetime | None = None
) -> None:
    """Schedule another try. One of a wake-up or a reminder may be neither moved nor
    later than its grace. That counts from the moment the first try was due, which
    ``deferred_since`` keeps from one to the next; ``since`` is for a row without it."""
    from control_plane.briefs.occurrences import catch_up  # it builds on this module

    await catch_up(session, brief)
    personal = brief.kind in PERSONAL_KINDS
    since = brief.deferred_since or since or at
    wanted = max(at, now)
    at = in_hours(brief, wanted)
    if personal and (at != wanted or at - since > timedelta(seconds=PERSONAL_GRACE_S)):
        if brief.status == BriefStatus.IN_PROGRESS:
            await _picked_up(session, brief, now)  # somebody, or a machine
        else:
            await fail(session, brief, "MISSED", now=now)
        return
    if has_lapsed(brief, at):
        if brief.status == BriefStatus.IN_PROGRESS:
            await _picked_up(session, brief, now)
        else:
            await fail(session, brief, "EXPIRED", now=now)
        return
    _move(brief, BriefEvent.RETRY)
    brief.next_attempt_at, brief.deferred_since, brief.failing_since = at, since if personal else None, None
    logger.info("brief %s: next attempt at %s", brief.id, at.isoformat())
    await announce(session, EventType.BRIEF_SCHEDULED, brief, now=now, next_attempt_at=at.isoformat())


async def _picked_up(session: AsyncSession, brief: CallBrief, now: datetime, *, at: datetime | None = None) -> None:
    """No more tries, though the last call was not answered as it should. Who asked to
    be woken hears that it may not have worked."""
    if brief.kind == "wakeup":
        brief.failure_reason = NOT_AWAKE
        await completion.tell_not_awake(session, brief, now=now)
    _done(brief, at or now)


def _done(brief: CallBrief, at: datetime | None) -> None:
    """``brief.completed`` follows from :func:`settle`, with the result."""
    _move(brief, BriefEvent.ENDED, BriefStatus.DONE)
    brief.completed_at = at
    brief.next_attempt_at = None


# --------------------------------------------------------------------------- #
#  After an attempt
# --------------------------------------------------------------------------- #


def _has_said(call: Call) -> bool:
    """Whether they asked for a later call, or said that it is done. That was stored at
    once, so it counts even if the worker was lost before its report."""
    return REMINDER_ANSWER in (call.call_metadata or {})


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
    """Decide what happens to the brief of a call that has ended, and finish it with
    the call's result once there is one. Safe to repeat."""
    if brief is None or call.ended_at is None:
        return
    await _decide(session, call, attempt, brief, answered=answered, now=now)
    if call.analysis_status != AnalysisStatus.PENDING:
        await completion.record_result(session, call, brief, now=now)


async def _decide(
    session: AsyncSession,
    call: Call,
    attempt: BriefAttempt | None,
    brief: CallBrief,
    *,
    answered: bool,
    now: datetime,
) -> None:
    status = BriefStatus(brief.status)
    if status.is_terminal:
        if status == BriefStatus.CANCELLED:
            brief.completed_at = brief.completed_at or call.ended_at
        return
    if status == BriefStatus.DRAFT:
        return  # a simulated call of a brief that nobody has scheduled
    if not await is_latest(session, brief, attempt):
        return
    if call.status == CallStatus.CANCELED:
        _move(brief, BriefEvent.CANCEL)
        brief.cancelled_at = brief.cancelled_at or call.ended_at
        brief.completed_at = call.ended_at
        brief.next_attempt_at = None
        await announce(session, EventType.BRIEF_CANCELLED, brief, now=now)
    elif _has_said(call) or (answered and not (call.answered_at is None and not _heard(call))):
        await _after_answer(session, call, attempt, brief, now)
    else:
        await _after_no_answer(session, call, attempt, brief, now)


async def _after_answer(
    session: AsyncSession, call: Call, attempt: BriefAttempt | None, brief: CallBrief, now: datetime
) -> None:
    if brief.status != BriefStatus.IN_PROGRESS:
        _move(brief, BriefEvent.ANSWERED)
        brief.next_attempt_at = None
    if attempt is None or brief.created_by == LAUNCHED or _has_said(call):
        return _done(brief, call.ended_at)

    policy = retry_policy(brief)
    if "answered" not in schedule_of(brief).stop_conditions:
        outcome: RetryOn | None = None
        # A phone can be picked up in one's sleep.
        asleep = brief.kind == "wakeup" and not is_awake(call)
        if asleep or not _heard(call):
            outcome = "no_response"
        elif "voicemail" in policy.only_if:
            if call.analysis_status == AnalysisStatus.PENDING:
                return None  # only the analysis can tell; it calls settle_analysed()
            outcome = "voicemail" if call.outcome == CallOutcome.VOICEMAIL else None
            # Without an analysis it may have been a machine. Not rung again: it may as well not.
            asleep = brief.kind == "wakeup" and call.analysis_status != AnalysisStatus.DONE
        if outcome and should_retry(outcome, policy, brief.attempts_made):
            over = min(call.ended_at or now, now) if brief.kind in PERSONAL_KINDS else now
            return await _again(session, brief, over + retry_delay(policy, brief.attempts_made), now=now)
        if asleep or (outcome == "voicemail" and brief.kind == "wakeup"):
            return await _picked_up(session, brief, now, at=call.ended_at)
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
        return await _again(session, brief, now + delay, now=now, since=brief.deferred_since)

    if (
        (call.status == CallStatus.DECLINED or (call.status in UNSURE and brief.kind in PERSONAL_KINDS))
        and call.sip_status_code is None
        and attempt.lease_until is not None
        and attempt.lease_until > now
        and brief.status == BriefStatus.DIALING
    ):
        return None  # the dialer that waits for the code is alive

    if brief.kind in PERSONAL_KINDS and attempt.refused_at is not None:
        if brief.status != BriefStatus.DIALING:
            return None  # the worker's report, after the next try was planned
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
            over = _rang_until(call, attempt, now) if brief.kind in PERSONAL_KINDS else now
            await _again(session, brief, over + retry_delay(policy, brief.attempts_made), now=now)
        return None  # scheduled already
    if outcome and outcome in policy.only_if:
        reason = "MAX_ATTEMPTS"
    await fail(session, brief, reason, now=now, event=_lost(brief))


def _rang_until(call: Call, attempt: BriefAttempt, now: datetime) -> datetime:
    """When an unanswered call was over, however late we hear of it."""
    over = min(call.ended_at or now, now)
    if attempt.sip_requested_at is not None:
        over = min(over, attempt.sip_requested_at + timedelta(seconds=RINGS_S))
    return over


def was_refused(call: Call, attempt: BriefAttempt, sip_status_code: int | None, *, at: datetime) -> bool:
    """Whether a SIP response that came ``at`` means that the carrier had no channel
    and no phone rang. Anything that speaks for ringing decides against it; the
    worker's word on when the call ended does not count."""
    return (
        sip_status_code in CONGESTION_CODES
        and attempt.sip_requested_at is not None
        and timedelta(0) <= at - attempt.sip_requested_at <= timedelta(seconds=REFUSED_WITHIN_S)
        and attempt.answered_at is None
        and call.answered_at is None
        and not call.transcript
        and not (call.call_metadata or {}).get("rang")  # the worker saw it ring
        # The worker may have reported first. Only "failed" says nothing about the phone.
        and call.status in (CallStatus.DIALING, CallStatus.FAILED, CallStatus.CANCELED)
    )


async def _when_lines_free(session: AsyncSession, brief: CallBrief, now: datetime) -> bool:
    """Try a refused wake-up again soon. False once its time has passed."""
    attempts = await session.execute(
        select(BriefAttempt).where(BriefAttempt.brief_id == brief.id).order_by(BriefAttempt.attempt_no.desc())
    )
    refused = list(itertools.takewhile(lambda attempt: attempt.refused_at is not None, attempts.scalars()))
    since = brief.deferred_since or refused[-1].sip_requested_at
    assert since is not None
    wait = min(CONGESTED_RETRY_S * 2 ** (len(refused) - 1), CONGESTED_RETRY_MAX_S)
    again = now + timedelta(seconds=wait * random.uniform(1 - JITTER, 1 + JITTER))
    if again - since > timedelta(seconds=PERSONAL_GRACE_S):
        return False
    brief.attempts_made = max(brief.attempts_made - 1, 0)  # nothing rang
    await _again(session, brief, again, now=now, since=since)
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
    "next_day",
    "retry_policy",
    "schedule_of",
    "settle",
    "was_refused",
]
