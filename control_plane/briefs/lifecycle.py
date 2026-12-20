"""How a call ends, whoever notices first (ARCHITECTURE §5.2, §5.3, §5.7).

Three parties learn how a call went: the dialer (the SIP response), the worker
(its reports) and the reconciler (silence). They race, repeat themselves and
die. Everything they write goes through this module, which holds these rules:

* Every writer locks the same rows in the same order: call, attempt, brief, then
  campaign contact, campaign and contact. Whoever comes second sees what the
  first one wrote.
* ``final_source`` only rises: none, reconciled, reported. A replayed report
  changes nothing.
* The SIP response decides between busy, declined and no answer. It may correct
  the status of a call the worker reported as unanswered, because the worker
  only sees that the line closed.
* Contact and campaign counters move once per call, however often it is written.
* Events are emitted in the transaction that writes what they report.
"""

from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import ColumnElement, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs import settle
from control_plane.briefs.settle import BLOCKED, UNKNOWN_OUTCOME
from control_plane.compliance import disclosure
from control_plane.db.models import (
    Agent,
    BriefAttempt,
    Call,
    CallBrief,
    Campaign,
    CampaignContact,
    PendingConfirmation,
    Workspace,
)
from control_plane.events.outbox import emit
from control_plane.events.types import EventType
from control_plane.jobs import enqueue
from control_plane.metering import pools
from control_plane.metering.ledger import upsert_usage
from control_plane.services import contacts as contact_service
from control_plane.tenancy.queries import get_scoped
from core.briefs.contract import (
    LAUNCHED,
    TERMINAL_BRIEF_STATUSES,
    AttemptState,
    BriefStatus,
    can_advance_attempt,
)
from core.briefs.outcome import ANSWERED, REQUEST_TERMINATED, UNANSWERED_STATUSES
from core.config.enums import (
    AnalysisStatus,
    CallDirection,
    CallStatus,
    CampaignStatus,
    FinalSource,
    TrustLevel,
    UsageCategory,
    UsagePool,
    UsageSourceKind,
)
from core.nlp import cards

logger = logging.getLogger(__name__)

ANALYSIS_JOB = "call.analyze"

#: All that is kept of what a verification call said (§11.1).
VERIFICATION_TRANSCRIPT = "[verification call]"

#: ``calls.ended_reason``: the worker died with the caller on the line.
WORKER_LOST = "worker_lost"

#: Statuses worth another attempt. ``declined`` is not one: the person said no.
RETRYABLE_STATUSES = frozenset({CallStatus.NO_ANSWER, CallStatus.BUSY, CallStatus.FAILED})
#: ...unless the call ended for one of these reasons. Dialling again after an
#: unknown outcome could ring a person twice; after a refusal it is pointless.
_FINAL_REASONS = frozenset({UNKNOWN_OUTCOME, BLOCKED})


def is_retryable(call: Call) -> bool:
    """Whether the campaign may call this person again. An answered call never is."""
    return (
        call.status in RETRYABLE_STATUSES
        and call.answered_at is None
        and call.ended_reason not in _FINAL_REASONS
    )


def retryable_calls() -> tuple[ColumnElement[bool], ...]:
    """:func:`is_retryable` as SQL conditions on ``calls``."""
    return (
        Call.status.in_(tuple(RETRYABLE_STATUSES)),
        Call.answered_at.is_(None),
        or_(Call.ended_reason.is_(None), Call.ended_reason.not_in(tuple(_FINAL_REASONS))),
    )


async def lock_call(
    session: AsyncSession, call_id: str
) -> tuple[Call | None, BriefAttempt | None, CallBrief | None]:
    """The call, its attempt and its brief, locked in that order."""
    call = await get_scoped(session, Call, call_id, for_update=True)
    if call is None:
        return None, None, None
    attempt = (
        await get_scoped(session, BriefAttempt, call.attempt_id, for_update=True)
        if call.attempt_id
        else None
    )
    brief = await get_scoped(session, CallBrief, call.brief_id, for_update=True) if call.brief_id else None
    return call, attempt, brief


def is_wanted(call: Call, brief: CallBrief | None) -> bool:
    """False once the call was hung up, failed or cancelled."""
    if call.ended_at is not None or call.final_source != FinalSource.NONE:
        return False
    if CallStatus(call.status).is_terminal:
        return False
    return brief is None or (
        brief.cancelled_at is None and BriefStatus(brief.status) not in TERMINAL_BRIEF_STATUSES
    )


async def mark_answered(
    session: AsyncSession,
    call_id: str,
    *,
    at: datetime,
    sip_call_id: str | None = None,
    sip_status_code: int | None = None,
) -> None:
    """Somebody picked up. Reported by both the dialer and the worker; repeats are harmless."""
    call, attempt, brief = await lock_call(session, call_id)
    if call is None:
        return
    if attempt is not None:
        if can_advance_attempt(attempt.state, AttemptState.ANSWERED):
            attempt.state, attempt.answered_at, attempt.call_status = AttemptState.ANSWERED, at, ANSWERED
        attempt.sip_call_id = attempt.sip_call_id or sip_call_id
        attempt.sip_status_code = attempt.sip_status_code or sip_status_code
    news = call.answered_at is None
    if news:
        call.answered_at = at
    call.sip_status_code = call.sip_status_code or sip_status_code
    if news and call.final_source != FinalSource.NONE:
        # Recorded as unanswered, and perhaps queued for another call.
        await _advance_campaign(session, call, brief, first=False, now=at)
        if (
            brief is not None
            and brief.status == BriefStatus.SCHEDULED
            and await settle.is_latest(session, brief, attempt)
        ):
            # They are on the line: the retry must not ring. The final report,
            # or the reconciler, closes the brief.
            brief.status, brief.next_attempt_at = BriefStatus.IN_PROGRESS, None
    if not is_wanted(call, brief):
        return
    call.status = CallStatus.IN_PROGRESS
    if brief is not None and brief.status == BriefStatus.DIALING:
        brief.status = BriefStatus.IN_PROGRESS
    if news:
        await emit_call_event(session, EventType.CALL_STARTED, call, at=at)


async def emit_call_event(session: AsyncSession, type: EventType, call: Call, *, at: datetime, **more: Any) -> None:
    """Nothing is said about a redacted call: it carried a verification code."""
    if call.redacted:
        return
    await emit(
        session,
        type,
        subject_type="call",
        subject_id=call.id,
        payload={
            "call_id": call.id,
            "agent_id": call.agent_id,
            "brief_id": call.brief_id,
            "contact_id": call.contact_id,
            "campaign_id": call.campaign_id,
            "direction": str(call.direction),
            "phone_number": call.phone_number,
            "status": str(call.status),
            **more,
        },
        occurred_at=at,
    )


def _end_event(call: Call) -> EventType:
    if call.status in UNANSWERED_STATUSES:
        return EventType.CALL_NOT_ANSWERED
    return EventType.CALL_FAILED if call.status == CallStatus.FAILED else EventType.CALL_ENDED


async def finalise(
    session: AsyncSession,
    call_id: str,
    *,
    status: str,
    source: FinalSource = FinalSource.REPORTED,
    transcript: list[dict[str, Any]] | None = None,
    events: list[dict[str, Any]] | None = None,
    metrics: dict[str, Any] | None = None,
    summary: str | None = None,
    outcome: str | None = None,
    sentiment: str | None = None,
    extracted: dict[str, Any] | None = None,
    error: str | None = None,
    recording_path: str | None = None,
    language: str | None = None,
    answered_at: datetime | None = None,
    ended_at: datetime | None = None,
    ended_reason: str | None = None,
    sip_status_code: int | None = None,
    sip_call_id: str | None = None,
    rang: bool = False,
    now: datetime | None = None,
) -> Call | None:
    """Write the durable record of a call that ended. Safe to repeat.

    ``source`` is ``reported`` for the worker's own account and ``reconciled``
    for everything the control plane worked out without it: a SIP response, a
    refused dial, a worker that vanished. A report replaces a reconciled record;
    nothing replaces a report except a SIP code correcting an unanswered status.
    """
    now = now or datetime.now(timezone.utc)
    call, attempt, brief = await lock_call(session, call_id)
    if call is None:
        logger.warning("finalise: no call record for %s", call_id)
        return None

    if rang:
        call.call_metadata = {**(call.call_metadata or {}), "rang": True}
    if call.redacted:
        # It spoke a code. Whatever a worker says about that is not kept, nor is the script.
        transcript = events = summary = outcome = sentiment = extracted = recording_path = None
        meta = call.call_metadata or {}
        if (meta.get("plan") or {}).get("script_ciphertext"):
            call.call_metadata = {**meta, "plan": {**meta["plan"], "script_ciphertext": None}}
    first = call.final_source == FinalSource.NONE
    if not first and (source == FinalSource.RECONCILED or call.final_source == FinalSource.REPORTED):
        if sip_status_code is not None:
            await _correct_unanswered(session, call, attempt, brief, status, sip_status_code, sip_call_id)
        if source == FinalSource.RECONCILED and attempt is not None:
            # The dialer has nothing more to say. The brief may have waited for it.
            attempt.lease_until = None
            await settle.settle(
                session, call, attempt, brief, answered=call.answered_at is not None, now=now
            )
            if attempt.refused_at is not None:  # the report has counted it
                await _record_usage(session, call, attempt, answered=False, now=now)
        return call

    # The worker can only report an answer it saw; a SIP code of 300 and up on
    # record means the dial got none.
    if call.answered_at is None:
        call.answered_at = answered_at
    answered = call.answered_at is not None or (
        bool(transcript) and not (call.sip_status_code and call.sip_status_code >= 300)
    )

    if attempt is not None and (answered or rang):
        attempt.refused_at = None  # the dialer, which spoke first, could not know

    known = None if first else call.status
    call.final_source, call.finalised_at = source, now
    informed = (
        first
        or answered
        or call.ended_reason == UNKNOWN_OUTCOME
        or call.sip_status_code == REQUEST_TERMINATED
    )
    if call.status != CallStatus.CANCELED and informed:
        # Otherwise the operator's hang-up, or the dialer's finer status, stands.
        call.status = _terminal(status, call_id)
        call.ended_reason = ended_reason[:64] if ended_reason else None
        if error is not None or not first:
            call.error = error
    elif call.ended_reason is None and ended_reason:
        call.ended_reason = ended_reason[:64]
    call.ended_at = _ended_at(call, ended_at, now)
    call.sip_status_code = sip_status_code or call.sip_status_code

    # The worker masks card numbers as they are said. This is for every other source.
    if transcript is not None:
        call.transcript = cards.mask_transcript(transcript)
    elif call.redacted and answered:
        call.transcript = [{"speaker": "agent", "text": VERIFICATION_TRANSCRIPT}]
    if events is not None:
        # Cap stored events - a long call can generate thousands, and the
        # detail view only ever renders a window of them.
        call.events = cards.mask_events(events[-1_000:])
    if recording_path is not None:
        call.recording_path = recording_path
    # The language actually spoken, which may differ from the agent's configured
    # output language when auto-detection switched mid-call.
    if language:
        call.language = language
    _write_metrics(call, metrics)

    await _analyse(
        session,
        call,
        first=first,
        now=now,
        result=cards.mask_value(
            {"summary": summary, "outcome": outcome, "sentiment": sentiment, "extracted": extracted}
        ),
    )
    _close_attempt(call, attempt, sip_call_id=sip_call_id)
    if source == FinalSource.REPORTED and answered:
        await _tell_unconfirmed(session, call, now=now)
    if call.status != known:  # a late report may turn "failed" into a real call
        await emit_call_event(
            session,
            _end_event(call),
            call,
            at=now,
            ended_reason=call.ended_reason,
            duration_s=call.duration_s,
            answered_at=call.answered_at.isoformat() if call.answered_at else None,
            ended_at=call.ended_at.isoformat() if call.ended_at else None,
        )
    await settle.settle(session, call, attempt, brief, answered=answered, now=now)
    unresolved = ended_reason in (UNKNOWN_OUTCOME, WORKER_LOST)
    await _record_usage(session, call, attempt, answered=answered, unresolved=unresolved, settled=not first, now=now)
    await disclosure.settle(session, call, attempt, at=now)
    await _advance_campaign(session, call, brief, first=first, now=now)
    await update_contact(session, call, count=first)
    return call


#: Nobody would notice until the phone stays silent.
_MISSED = {"reminder.create": "Reminder", "wakeup.create": "Wake-up call"}


async def _tell_unconfirmed(session: AsyncSession, call: Call, *, now: datetime) -> None:
    """The caller asked for a reminder, but was gone before a clear yes. One report per call comes here."""
    stmt = select(PendingConfirmation).where(
        PendingConfirmation.workspace_id == call.workspace_id,
        PendingConfirmation.call_id == call.id,
        PendingConfirmation.tool_name.in_(_MISSED),
        PendingConfirmation.consumed_at.is_(None),
    )
    for pending in (await session.execute(stmt)).scalars():
        pending.consumed_at = now
        await emit(
            session,
            EventType.NOTIFICATION_CREATED,
            subject_type="call",
            subject_id=call.id,
            payload={
                "title": f"{_MISSED[pending.tool_name]} not set: the call ended before you confirmed",
                "body": f"You were asked: {pending.readback}",
                "channels": ["telegram", "dashboard"],
            },
            occurred_at=now,
        )


def _terminal(status: str, call_id: str) -> CallStatus:
    """A worker of another version may send a status this one does not know."""
    try:
        value = CallStatus(status)
    except ValueError:
        value = None
    if value is None or not value.is_terminal:
        logger.error("call %s ended with status %r; stored as failed", call_id, status)
        return CallStatus.FAILED
    return value


def _ended_at(call: Call, reported: datetime | None, now: datetime) -> datetime:
    """The reported time, which matters when the report was spooled for hours."""
    if reported is None:
        return call.ended_at or now
    return min(max(reported, call.answered_at or call.started_at or call.created_at), now)


def _number(value: Any) -> float:
    """A finite, non-negative float; metrics come over the wire."""
    try:
        number = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) and number >= 0 else 0.0


def _write_metrics(call: Call, metrics: dict[str, Any] | None) -> None:
    if metrics:
        cost = metrics.get("cost") or {}
        call.metrics = metrics
        call.duration_s = _number(metrics.get("duration_s"))
        call.turns = int(_number(metrics.get("turns")))
        call.interruptions = int(_number(metrics.get("interruptions")))
        call.cost_total = _number(cost.get("total"))
        call.cost_breakdown = cost
        call.avg_latency_ms = _number((metrics.get("latency") or {}).get("avg_response_ms"))
        call.providers_used = metrics.get("providers", {}) or call.providers_used
    if not call.duration_s:
        # Ringing is not talk time, so a dialled call counts from its answer.
        since = call.answered_at
        if since is None and call.direction != CallDirection.OUTBOUND:
            since = call.started_at
        if since is not None and call.ended_at is not None:
            call.duration_s = max((call.ended_at - since).total_seconds(), 0.0)


async def _correct_unanswered(
    session: AsyncSession,
    call: Call,
    attempt: BriefAttempt | None,
    brief: CallBrief | None,
    status: str,
    sip_status_code: int,
    sip_call_id: str | None,
) -> None:
    """The SIP response came after the worker's "the line closed"."""
    if call.answered_at is not None or call.sip_status_code is not None:
        return
    if sip_status_code == REQUEST_TERMINATED:
        return
    call.sip_status_code = sip_status_code
    if attempt is not None:
        attempt.sip_status_code, attempt.sip_call_id = sip_status_code, sip_call_id or attempt.sip_call_id
        attempt.call_status = status
        if can_advance_attempt(attempt.state, AttemptState.ENDED):
            attempt.state, attempt.ended_at = AttemptState.ENDED, call.ended_at
    if call.status in (status, CallStatus.CANCELED):
        return
    logger.info("call %s: %s corrected to %s (SIP %d)", call.id, call.status, status, sip_status_code)
    call.status, call.ended_reason = status, status
    await _advance_campaign(session, call, brief, first=False, now=call.finalised_at)


def _close_attempt(call: Call, attempt: BriefAttempt | None, *, sip_call_id: str | None) -> None:
    """An attempt that never reached SIP is left to the dialer, which deletes the
    room and abandons it. The lease stays while a dialer may still hold the SIP
    response; :func:`finalise` clears it when that arrives."""
    if attempt is None:
        return
    target = AttemptState.UNKNOWN if call.ended_reason == UNKNOWN_OUTCOME else AttemptState.ENDED
    if can_advance_attempt(attempt.state, target):
        attempt.state = target
        attempt.ended_at = call.ended_at
        attempt.call_status = str(call.status)
        attempt.sip_status_code = call.sip_status_code
        attempt.sip_call_id = sip_call_id or attempt.sip_call_id
        attempt.error = call.error
    if call.final_source == FinalSource.RECONCILED or call.status not in settle.UNSURE:
        attempt.lease_until = None


async def settle_analysed(
    session: AsyncSession, call: Call, attempt: BriefAttempt | None, brief: CallBrief | None, *, now: datetime
) -> None:
    """The analysis of a call is over, with or without a result. Its brief may have
    waited to hear whether a machine picked up, and ``brief.completed`` for this."""
    if brief is not None and brief.status in (BriefStatus.IN_PROGRESS, BriefStatus.DONE):
        await settle.settle(session, call, attempt, brief, answered=True, now=now)


async def settle_overdue(session: AsyncSession, call_id: str, *, now: datetime) -> bool:
    """Decide a brief without the report it waited for: the dialer died before the
    SIP code came, or the analysis never ran."""
    call, attempt, brief = await lock_call(session, call_id)
    if call is None or brief is None or call.final_source == FinalSource.NONE:
        return False
    if attempt is not None:
        attempt.lease_until = None
    if call.analysis_status == AnalysisStatus.PENDING:
        call.analysis_status = AnalysisStatus.FAILED
    before = brief.status
    await settle.settle(
        session, call, attempt, brief, answered=brief.status == BriefStatus.IN_PROGRESS, now=now
    )
    return brief.status != before


# --------------------------------------------------------------------------- #
#  Usage
# --------------------------------------------------------------------------- #


async def usage_pool(session: AsyncSession, call: Call, attempt: BriefAttempt | None) -> UsagePool:
    """The daily budget a call draws from (§6.7)."""
    if call.direction == CallDirection.INBOUND and (pool := (call.call_metadata or {}).get("pool")):
        return UsagePool(pool)  # on the shared number it depends on the PIN
    purpose = attempt.effective_purpose if attempt else None
    if purpose == "personal_self":
        return UsagePool.SELF
    if purpose == "verification":
        return UsagePool.PLATFORM
    trust = (
        await session.execute(select(Workspace.trust_level).where(Workspace.id == call.workspace_id))
    ).scalar_one_or_none()
    return UsagePool.APPROVED if trust == TrustLevel.APPROVED else UsagePool.SANDBOX


def _line_open(call: Call) -> float:
    """How long the carrier charges for: at least as long as the worker measured."""
    since = call.answered_at
    if since is None and call.direction != CallDirection.OUTBOUND:
        since = call.started_at
    if since is None or call.ended_at is None:
        return call.duration_s or 0.0
    return max(call.duration_s or 0.0, (call.ended_at - since).total_seconds())


async def _record_usage(
    session: AsyncSession, call: Call, attempt: BriefAttempt | None, *, answered: bool, unresolved: bool = False,
    settled: bool = False, now: datetime,
) -> None:
    """Absolute values, so a replayed or upgraded record never counts twice.

    Only a call that certainly did not happen, or certainly was not answered, gives
    its booking back. ``unresolved``: the reporter does not know how it ended.
    ``settled``: the ledger holds what the reconciler charged; a late report can only
    raise that, since the line may have been open after the worker had stopped.
    """
    if attempt is not None:
        happened = AttemptState(attempt.state).possibly_dialed
    else:
        happened = call.started_at is not None
    if not happened:
        # What the gate booked for it is free again.
        await pools.release(session, call.id, kinds=(UsageSourceKind.CALL, UsageSourceKind.WEB_CALL))
        return
    talked = answered or call.direction != CallDirection.OUTBOUND
    seconds = _line_open(call) if talked or unresolved else 0.0
    refused = attempt is not None and attempt.refused_at is not None and not answered
    # The worker knows neither what the carrier charges nor every provider's price,
    # so its figure can only raise the cost.
    cost = max(call.cost_total or 0.0, pools.call_cost(seconds))
    unknown = not call.metrics and (talked or unresolved)
    if unknown and (booked := await pools.booked(session, call.id)) and booked >= cost:
        return  # nobody measured it, so what was booked stands
    if settled:
        seconds = max(seconds, await pools.booked(session, call.id, UsageCategory.SECONDS))
        cost = max(cost, await pools.booked(session, call.id))
    pool = await usage_pool(session, call, attempt)
    kind = UsageSourceKind.WEB_CALL if call.direction == CallDirection.WEB else UsageSourceKind.CALL
    for category, amount in (
        (UsageCategory.CALLS, 0 if refused else 1),
        (UsageCategory.SECONDS, round(seconds, 3)),
        (UsageCategory.USD, round(cost, 6)),
    ):
        await upsert_usage(
            session,
            workspace_id=call.workspace_id,
            at=call.started_at or call.created_at or now,
            source_kind=kind,
            source_id=call.id,
            category=category,
            pool=pool,
            amount=amount,
        )


# --------------------------------------------------------------------------- #
#  Analysis
# --------------------------------------------------------------------------- #


async def _analyse(
    session: AsyncSession, call: Call, *, first: bool, now: datetime, result: dict[str, Any]
) -> None:
    """Store the analysis the report came with, or ask for one."""
    provided = any(value not in (None, {}) for value in result.values())
    if not first or provided or call.transcript:
        call.analysis_rev += 1
    if provided:
        # A simulated call, or a worker from before analysis moved here.
        for name, value in result.items():
            if value is not None:
                setattr(call, name, value)
        call.analysis_status = AnalysisStatus.DONE
    elif call.transcript and not call.redacted:
        call.analysis_status = AnalysisStatus.PENDING
        await enqueue(
            session,
            ANALYSIS_JOB,
            {"call_id": call.id, "rev": call.analysis_rev},
            key=f"analyze:{call.id}:{call.analysis_rev}",
            run_at=now,
        )
    else:
        call.analysis_status = AnalysisStatus.SKIPPED


# --------------------------------------------------------------------------- #
#  CRM and campaigns
# --------------------------------------------------------------------------- #


async def update_contact(session: AsyncSession, call: Call, *, count: bool) -> None:
    """Fold the call into the CRM record.

    Inbound calls are linked here rather than at dispatch, because the caller's
    number is not known until the SIP participant joins.
    """
    if not call.contact_id:
        await contact_service.attach_to_call(session, call, source="inbound")
        if not call.contact_id:
            return

    # The post-call follow-up travels in `extracted`; it is an instruction for
    # us, not a fact about the caller, so it is split back out rather than being
    # written to the contact as a captured field.
    captured = dict(call.extracted or {})
    follow_up = str(captured.pop("follow_up", "") or "")

    await contact_service.record_call_result(
        session,
        call,
        captures=captured,
        follow_up=follow_up,
        promote=await _capture_promotions(session, call.agent_id),
        count=count,
    )


async def _capture_promotions(session: AsyncSession, agent_id: str | None) -> dict[str, str]:
    """Which captured keys this agent promotes to contact attributes."""
    if not agent_id:
        return {}
    agent = await get_scoped(session, Agent, agent_id)
    if agent is None:
        return {}
    return {
        field["name"]: field["maps_to"]
        for field in (agent.config or {}).get("capture_fields") or []
        if field.get("maps_to")
    }


async def _advance_campaign(
    session: AsyncSession, call: Call, brief: CallBrief | None, *, first: bool, now: datetime | None
) -> None:
    """Update the campaign's contact and schedule a retry if warranted. A brief
    that retries by itself is only mirrored.

    ``first=False`` is a better record of a call already counted: only the
    decision is revised, and only while this is still the contact's latest call.
    """
    if not call.campaign_id:
        return
    contact = (
        await session.execute(
            select(CampaignContact)
            .where(
                CampaignContact.campaign_id == call.campaign_id,
                CampaignContact.phone_number == call.phone_number,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if contact is None or (not first and contact.last_call_id != call.id):
        return
    campaign = await get_scoped(session, Campaign, call.campaign_id, for_update=True)
    if campaign is None:
        return

    was_done = not first and contact.status != CallStatus.QUEUED
    if first:
        contact.last_call_id = call.id
        contact.attempts += 1

    # A report may arrive days late: a completed campaign calls nobody again.
    over = campaign.status == CampaignStatus.COMPLETED
    launched = brief is None or brief.created_by == LAUNCHED
    if launched and is_retryable(call) and contact.attempts < campaign.max_attempts and not over:
        contact.status = CallStatus.QUEUED
        contact.next_attempt_at = (now or datetime.now(timezone.utc)) + timedelta(
            minutes=campaign.retry_delay_minutes
        )
        if was_done:
            campaign.completed_contacts -= 1
        logger.info("campaign %s: retrying %s after %s", campaign.id, contact.id, contact.next_attempt_at)
    else:
        contact.status = call.status
        contact.next_attempt_at = None
        if not was_done:
            campaign.completed_contacts += 1


__all__ = [
    "ANALYSIS_JOB",
    "BLOCKED",
    "RETRYABLE_STATUSES",
    "UNANSWERED_STATUSES",
    "UNKNOWN_OUTCOME",
    "WORKER_LOST",
    "finalise",
    "is_retryable",
    "is_wanted",
    "lock_call",
    "mark_answered",
    "retryable_calls",
    "settle_analysed",
    "settle_overdue",
    "update_contact",
    "usage_pool",
]
