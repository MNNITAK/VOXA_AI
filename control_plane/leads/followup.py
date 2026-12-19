"""Calling leads again, by rule or because the owner says so (ARCHITECTURE §11.2 B4, finding 17).

Nothing here dials. A recall is a brief of kind ``recall`` for the scheduler, and
the gate decides about it like about any other: it is ``promotional``.

:func:`review` is the one place that decides. It runs under the lead's lock, after
every score and every change by the owner, and may run twice: a lead has at most one
recall waiting, and each step of a rule is taken once (``followup_runs``). A recall
it no longer wants is marked first, and cancelled by :func:`sweep` after the commit:
a call holds its own locks in the other order.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import ValidationError
from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs import service as briefs
from control_plane.briefs.cancel import cancel_and_hang_up, cancel_brief
from control_plane.compliance.gate import parse_window
from control_plane.db.models import (
    Agent,
    BriefAttempt,
    Call,
    CallBrief,
    Contact,
    Event,
    FollowUpRun,
    Lead,
    LeadScoreHistory,
    Workspace,
)
from control_plane.db.session import session_scope
from control_plane.events.outbox import emit
from control_plane.events.types import EventType
from control_plane.leads import calls, service
from control_plane.leads.schemas import FollowUpPolicy
from control_plane.notify.notices import CHANNELS
from control_plane.services.telephony import telephony
from control_plane.tenancy.queries import get_scoped, require_scoped
from control_plane.tenancy.scope import require_tenant_scope
from core.briefs.contract import TERMINAL_BRIEF_STATUSES, BriefCreate, BriefStatus
from core.briefs.outcome import UNANSWERED_STATUSES
from core.briefs.schedule import into_window
from core.config.enums import (
    AnalysisStatus,
    CallDirection,
    CallStatus,
    FollowUpState,
    FollowUpStatus,
    LeadTemperature,
)
from core.config.settings import get_settings

logger = logging.getLogger(__name__)

ENGINE = "system:lead_engine"
HOT, WARM = "hot_recall", "warm_sequence"
#: Time for the owner to change their mind when a recall would be due at once.
NOTICE = timedelta(minutes=15)
#: A recall that could not be made by then is of no use any more.
GOOD_FOR = timedelta(days=2)
#: For the result of a call that was answered.
_RESULT_WITHIN = timedelta(hours=1)
#: How soon the dialer asks again about a lead that is being changed, or whose last
#: conversation is still being analysed.
_BUSY, _ANALYSIS = timedelta(seconds=5), timedelta(minutes=1)
LEAD_CHANGED = "LEAD_CHANGED"
_EVER = datetime.min.replace(tzinfo=timezone.utc)

_TERMINAL = tuple(str(status) for status in TERMINAL_BRIEF_STATUSES)
#: The phone does not ring yet, or nobody has picked up.
_STOPPABLE = (BriefStatus.SCHEDULED, BriefStatus.DIALING)


@dataclass(frozen=True)
class _At:
    """The moment a decision is made, for code that asks a clock."""

    moment: datetime

    def now(self) -> datetime:
        return self.moment

    def monotonic(self) -> float:
        return self.moment.timestamp()


class Refused(Exception):
    """This lead may not be called (409). Safe to show."""


# --------------------------------------------------------------------------- #
#  The decision
# --------------------------------------------------------------------------- #


async def review(session: AsyncSession, lead: Lead, *, now: datetime, fresh: bool = False) -> None:
    """Bring the recalls of a locked lead in line with what is known about it.

    ``fresh``: they were just spoken to, or the owner asked for follow-up. Only that
    wakes a lead that was parked.
    """
    policy = (await service.get_policy(session)).followup
    contact = await require_scoped(session, Contact, lead.contact_id)
    run, brief = await _waiting(session, lead)
    since = None
    if run is not None and (brief is None or brief.status in _TERMINAL):
        if brief is not None and _result_is_coming(brief, now):
            return
        _settle(lead, run, brief)
        since, run, brief = brief.completed_at if brief else None, None, None

    if lead.stage in service.DONE or await calls.opted_out(session, contact):
        service.stop_followups(lead)
    wanted = policy.enabled and (
        lead.followup_state == FollowUpState.ACTIVE or (fresh and lead.followup_state == FollowUpState.PARKED)
    )
    rule = _rule(lead, policy) if wanted else None

    if run is not None:
        if brief.status == BriefStatus.IN_PROGRESS:
            return  # they are talking; the end of the call leads here again
        if rule and (brief.status == BriefStatus.DIALING or _still_right(lead, run, rule)):
            return
        _supersede(lead, run, brief)
        await session.flush()
    if not wanted or await _planned_by_the_owner(session, lead):
        return
    await _plan(session, lead, contact, rule, policy, now=now, since=since)


@dataclass(frozen=True)
class _Rule:
    name: str
    gaps: tuple[timedelta, ...]


def _still_right(lead: Lead, run: FollowUpRun, rule: _Rule) -> bool:
    """Not if they were spoken to since, or another rule holds for them now."""
    if run.rule != rule.name or run.step > len(rule.gaps):
        return False
    spoken = lead.last_interaction_at
    return spoken is None or run.due_at is None or spoken + rule.gaps[run.step - 1] <= run.due_at


def _rule(lead: Lead, policy: FollowUpPolicy) -> _Rule | None:
    if lead.temperature == LeadTemperature.HOT:
        gap = timedelta(hours=policy.hot_recall_after_h)
        return _Rule(HOT, (gap,) * policy.hot_recall_max)
    if lead.temperature == LeadTemperature.WARM:
        return _Rule(WARM, tuple(timedelta(days=days) for days in policy.warm_gap_days[: policy.warm_max]))
    return None


def _is_stopped(lead: Lead) -> bool:
    return lead.stage in service.DONE or lead.followup_state in (FollowUpState.PAUSED, FollowUpState.STOPPED)


async def recheck(
    session: AsyncSession, brief: CallBrief, *, now: datetime, by_hand: bool
) -> tuple[str, datetime | None] | None:
    """For the dialer, as it claims the call of a lead. None: go ahead. Otherwise why not,
    and when to ask again; without a time, never.

    The lead of an automatic recall stays locked until the claim is stored, so no rule
    decides about it meanwhile. ``by_hand``: the owner wants this call at this moment.
    """
    automatic = brief.created_by == ENGINE
    if not automatic and brief.lead_id is None:
        return None
    query = select(Lead).where(Lead.id == brief.lead_id).execution_options(populate_existing=True)
    if automatic:
        # Never waits: the dialer holds locks that everybody needs.
        query = query.with_for_update(skip_locked=True, key_share=True)
    lead = (await session.execute(query)).scalar_one_or_none()
    if lead is None:
        if brief.lead_id and await get_scoped(session, Lead, brief.lead_id):
            return "LEAD_BUSY", now + _BUSY
        return "LEAD_GONE", None
    contact = await require_scoped(session, Contact, lead.contact_id)

    if not automatic:
        if _is_stale(lead, brief):
            await _tell_owner(session, lead, brief, now=now)
            return LEAD_CHANGED, None
        if not by_hand and await _conversation_open(session, contact, now=now):
            return "ANALYSIS_PENDING", now + _ANALYSIS
        return None

    policy = (await service.get_policy(session)).followup
    run, waiting = await _waiting(session, lead)
    rule = _rule(lead, policy)
    if not policy.enabled:
        return "FOLLOWUP_OFF", None
    if await calls.opted_out(session, contact):
        return "ON_DNC", None
    if _is_stopped(lead):
        return "FOLLOWUP_STOPPED", None
    if run is None or waiting is None or waiting.id != brief.id or rule is None or rule.name != run.rule:
        return "FOLLOWUP_SUPERSEDED", None
    if lead.auto_recalls_total >= policy.total_max and not await _was_counted(session, brief):
        return "FOLLOWUP_CAP", None
    if run.step > len(rule.gaps):
        return "FOLLOWUP_CAP", None
    if await _conversation_open(session, contact, now=now):
        return "ANALYSIS_PENDING", now + _ANALYSIS
    workspace = await session.get(Workspace, require_tenant_scope().workspace_id)
    zone = _zone(contact, workspace)
    day_after = await _day_after_rejection(session, contact, zone)
    if day_after is not None and day_after > now:
        return "REJECTED_TODAY", into_window(day_after, *parse_window(get_settings().calling_window), zone)
    return None


async def count(session: AsyncSession, brief: CallBrief) -> None:
    """The dialer is about to ring: from here on this recall counts, whatever comes of it.
    Once per recall, however often the carrier is asked. The lead is locked by :func:`recheck`."""
    if brief.created_by == ENGINE and brief.lead_id and not await _was_counted(session, brief):
        lead = await require_scoped(session, Lead, brief.lead_id)
        lead.auto_recalls_total += 1


async def _was_counted(session: AsyncSession, brief: CallBrief) -> bool:
    """An attempt whose call the gate allowed has a permit."""
    found = await session.execute(
        select(BriefAttempt.id)
        .where(BriefAttempt.brief_id == brief.id, BriefAttempt.permit_nonce.is_not(None))
        .limit(1)
    )
    return found.first() is not None


async def _conversation_open(session: AsyncSession, contact: Contact, *, now: datetime) -> bool:
    """Whether somebody talks with them now, or has just done so and the lead does not
    say yet how that went. Not for longer than an analysis may take."""
    found = await session.execute(
        select(Call)
        .where(
            Call.phone_number == contact.phone_number,
            Call.analysis_status.not_in((AnalysisStatus.FAILED, AnalysisStatus.SKIPPED)),
            or_(
                and_(Call.status == CallStatus.IN_PROGRESS, Call.ended_at.is_(None),
                     Call.created_at > now - _RESULT_WITHIN),
                and_(Call.status == CallStatus.COMPLETED, Call.ended_at > now - _RESULT_WITHIN),
            ),
        )
        .order_by(Call.created_at.desc())
        .limit(5)
    )
    for call in found.scalars():
        if await calls.excluded(session, call):
            continue
        if call.ended_at is None or call.analysis_status != AnalysisStatus.DONE:
            return True
        scored = await session.execute(
            select(LeadScoreHistory.id).where(LeadScoreHistory.call_id == call.id).limit(1)
        )
        if scored.first() is None:
            return True
    return False


async def _day_after_rejection(session: AsyncSession, contact: Contact, zone: str) -> datetime | None:
    """Midnight, where they are, after the last time they pressed "decline"."""
    found = await session.execute(
        select(func.max(Call.ended_at)).where(
            Call.phone_number == contact.phone_number, Call.direction == CallDirection.OUTBOUND,
            Call.status == CallStatus.DECLINED,
        )
    )
    rejected = found.scalar_one_or_none()
    if rejected is None:
        return None
    tz = ZoneInfo(zone)
    day = rejected.astimezone(tz).date() + timedelta(days=1)
    return datetime.combine(day, time.min, tzinfo=tz).astimezone(timezone.utc)


def _zone(contact: Contact, workspace: Workspace) -> str:
    return contact.timezone or workspace.timezone or get_settings().default_timezone


async def _waiting(session: AsyncSession, lead: Lead) -> tuple[FollowUpRun | None, CallBrief | None]:
    run = (
        await session.execute(
            select(FollowUpRun)
            .where(FollowUpRun.lead_id == lead.id, FollowUpRun.status == FollowUpStatus.SCHEDULED)
            .limit(1)
        )
    ).scalar_one_or_none()
    brief = await get_scoped(session, CallBrief, run.brief_id) if run and run.brief_id else None
    return run, brief


def _result_is_coming(brief: CallBrief, now: datetime) -> bool:
    return (
        brief.status == BriefStatus.DONE
        and brief.result is None
        and brief.completed_at is not None
        and now - brief.completed_at < _RESULT_WITHIN
    )


def _settle(lead: Lead, run: FollowUpRun, brief: CallBrief | None) -> None:
    """The recall is over, however it went."""
    lead.next_followup_at = None
    run.reason = brief.failure_reason if brief else "BRIEF_DELETED"
    if brief is not None and brief.attempts_made:
        run.status = FollowUpStatus.DONE
    elif brief is not None and brief.status == BriefStatus.CANCELLED:
        run.status = FollowUpStatus.SUPERSEDED
    else:
        run.status = FollowUpStatus.SKIPPED
    if lead.followup_state == FollowUpState.ACTIVE:
        if brief is not None and brief.status == BriefStatus.CANCELLED:
            if brief.failure_reason:  # the dialer, see recheck()
                return
            lead.followup_state = FollowUpState.PAUSED  # the owner cancelled it
        elif run.status == FollowUpStatus.SKIPPED:
            # Not allowed, or never possible. Another try would end the same way.
            lead.followup_state = FollowUpState.PARKED


def _supersede(lead: Lead, run: FollowUpRun, brief: CallBrief) -> None:
    lead.next_followup_at = None
    # One that is dialling may have rung, and was counted.
    dialling = brief.status == BriefStatus.DIALING
    run.status = FollowUpStatus.DONE if dialling else FollowUpStatus.SUPERSEDED


async def _planned_by_the_owner(session: AsyncSession, lead: Lead) -> bool:
    return await _manual(session, lead) is not None


async def _plan(
    session: AsyncSession, lead: Lead, contact: Contact, rule: _Rule | None, policy: FollowUpPolicy,
    *, now: datetime, since: datetime | None,
) -> None:
    """The next step of ``rule``, or nothing more for this lead."""
    runs = {
        run.step: run
        for run in (
            await session.execute(
                select(FollowUpRun).where(
                    FollowUpRun.lead_id == lead.id, FollowUpRun.rule == (rule.name if rule else "")
                )
            )
        ).scalars()
    }
    # A step that was superseded did not ring, so it can be taken after all.
    free = (
        step for step in range(1, len(rule.gaps) + 1 if rule else 1)
        if step not in runs or runs[step].status == FollowUpStatus.SUPERSEDED
    )
    step = next(free, None)
    if rule is None or step is None or lead.auto_recalls_total >= policy.total_max:
        lead.followup_state = FollowUpState.PARKED
        return

    workspace = await session.get(Workspace, require_tenant_scope().workspace_id)
    zone = _zone(contact, workspace)
    last = max((at for at in (lead.last_interaction_at, since) if at is not None), default=now)
    due = max(last + rule.gaps[step - 1], now + NOTICE)
    if day_after := await _day_after_rejection(session, contact, zone):
        due = max(due, day_after)
    due = into_window(due, *parse_window(get_settings().calling_window), zone)

    # Last look before anything is planned. The lead is locked. The setting is held: who
    # switches follow-up off waits for this recall, and then takes it back. An opt-out
    # stored from here on does so too, through consent_changed().
    if not (await service.get_policy(session, hold=True)).followup.enabled:
        return
    if _is_stopped(lead) or await calls.opted_out(session, contact):
        service.stop_followups(lead)
        return

    run = runs.get(step)
    if run is None:
        run = FollowUpRun(lead_id=lead.id, rule=rule.name, step=step)
        session.add(run)
    run.brief_id, run.due_at, run.reason, run.updated_at = None, due, None, now
    lead.followup_step += 1
    try:
        brief = await _recall(
            session, lead, contact, workspace, created_by=ENGINE, run_at=due, zone=zone, now=now,
            key=f"recall:{lead.id}:{rule.name}:{step}:{int(now.timestamp() * 1000)}",
        )
    except (Refused, briefs.Invalid, ValidationError) as exc:
        logger.warning("lead %s: no recall: %s", lead.id, type(exc).__name__)
        run.status, run.reason = FollowUpStatus.SKIPPED, "AGENT_NOT_READY"
        lead.followup_state, lead.next_followup_at = FollowUpState.PARKED, None
        return
    run.status, run.brief_id = FollowUpStatus.SCHEDULED, brief.id
    lead.followup_state, lead.next_followup_at = FollowUpState.ACTIVE, due
    await session.flush()


async def _recall(
    session: AsyncSession, lead: Lead, contact: Contact, workspace: Workspace, *, created_by: Any,
    run_at: datetime | None, zone: str, key: str, now: datetime, note: str = "",
) -> CallBrief:
    agent = await get_scoped(session, Agent, lead.agent_id) if lead.agent_id else None
    if agent is None or not agent.is_active:
        raise Refused("the agent that spoke with this lead is gone or switched off")
    last = await get_scoped(session, Call, lead.last_call_id) if lead.last_call_id else None
    doubts = service.signals_of(lead).objections
    facts = {
        "last conversation": last.summary[:1_500] if last and last.summary else "",
        "their doubts": ", ".join(doubts)[:1_000],
        "next step": (lead.next_action or "")[:500],
    }
    spec = BriefCreate.model_validate({
        "kind": "recall",
        "target": {
            "phone": contact.phone_number, "contact_id": contact.id, "name": contact.name,
            "timezone": contact.timezone,
        },
        "agent_id": agent.id,
        "objective": note or (
            "Call this person again about what they showed interest in earlier. Say that you spoke before, "
            "answer open questions and agree on the next step. If they are not interested, thank them and end the call."
        ),
        "context": {"facts": {name: text for name, text in facts.items() if text}},
        # One ring is one step: a retry would go past the limits of the rules.
        "schedule": {
            "timezone": zone, "run_at": run_at, "retries": {"max": 0},
            "expires_at": (run_at + GOOD_FOR) if run_at else None,
        },
        "idempotency_key": key,
        "self_demo": lead.is_demo,
    })
    brief, _ = await briefs.create(
        session, spec, user_id=workspace.owner_user_id, created_by=created_by, schedule=True, system_key=True,
        clock=_At(now),
    )
    brief.lead_id = lead.id
    await session.flush()
    return brief


# --------------------------------------------------------------------------- #
#  After the commit
# --------------------------------------------------------------------------- #


async def sweep(lead_id: str, *, now: datetime) -> None:
    """Cancel recalls that :func:`review` no longer wants, and calls the owner had planned
    before the lead declined, booked or was closed or paused. Safe to repeat."""
    async with session_scope() as session:
        wanted = exists().where(
            FollowUpRun.brief_id == CallBrief.id, FollowUpRun.status == FollowUpStatus.SCHEDULED
        )
        found = await session.execute(
            select(CallBrief.id).where(
                CallBrief.lead_id == lead_id, CallBrief.created_by == ENGINE,
                CallBrief.status.in_(_STOPPABLE), ~wanted,
            )
        )
        unwanted = list(found.scalars())
        found = await session.execute(
            select(CallBrief.id)
            .join(Lead, Lead.id == CallBrief.lead_id)
            .where(
                CallBrief.lead_id == lead_id, CallBrief.created_by != ENGINE,
                CallBrief.status == BriefStatus.SCHEDULED, CallBrief.created_at < Lead.halted_at,
            )
        )
        stale = list(found.scalars())
    for brief_id in unwanted:
        async with session_scope() as session:
            await cancel_and_hang_up(session, brief_id, now=now, reason="superseded")
    for brief_id in stale:
        async with session_scope() as session:
            rooms = await cancel_brief(session, brief_id, now=now, reason=LEAD_CHANGED.lower())
            brief = await require_scoped(session, CallBrief, brief_id)
            lead = await get_scoped(session, Lead, lead_id)
            if brief.status == BriefStatus.CANCELLED and lead is not None:
                brief.failure_reason = brief.failure_reason or LEAD_CHANGED
                await _tell_owner(session, lead, brief, now=now)
        for room in rooms:
            await telephony.hangup(room)


def _is_stale(lead: Lead, brief: CallBrief) -> bool:
    """The owner planned it before the lead changed, not knowing."""
    return lead.halted_at is not None and brief.created_at < lead.halted_at


async def _tell_owner(session: AsyncSession, lead: Lead, brief: CallBrief, *, now: datetime) -> None:
    """Once per call. The brief is locked."""
    uid = str(uuid.uuid5(uuid.NAMESPACE_OID, f"lead_changed:{brief.id}"))
    if (await session.execute(select(Event.id).where(Event.event_uid == uid))).first():
        return
    contact = await require_scoped(session, Contact, lead.contact_id)
    signals = service.signals_of(lead)
    if await calls.opted_out(session, contact):
        why = "they asked not to be called"
    elif lead.stage in service.DONE:
        why = f"the lead is now {lead.stage}"
    elif signals.not_interested:
        why = "they said they are not interested"
    elif lead.followup_state == FollowUpState.PAUSED:
        why = "calls to this lead were paused"
    else:
        why = "the lead has changed since"
    who = brief.target_name or brief.target_phone
    await emit(
        session, EventType.NOTIFICATION_CREATED, subject_type="brief", subject_id=brief.id, event_uid=uid,
        payload={
            "title": f"The planned call to {who} was cancelled",
            "body": f"Reason: {why}. You can still plan a new call on the lead's page.",
            "channels": list(CHANNELS),
        },
        occurred_at=now,
    )


async def review_now(lead_id: str, *, now: datetime, fresh: bool = False) -> None:
    async with session_scope() as session:
        lead = await get_scoped(session, Lead, lead_id, for_update=True)
        if lead is None:
            return
        await review(session, lead, now=now, fresh=fresh)
    await sweep(lead_id, now=now)


async def after_brief(brief_id: str, *, now: datetime) -> None:
    """A planned call of a lead is over. Nothing to do if its score is still to come."""
    async with session_scope() as session:
        brief = await get_scoped(session, CallBrief, brief_id)
        if brief is None or brief.lead_id is None:
            return
        lead_id = brief.lead_id
        call = (
            await session.execute(
                select(Call).where(Call.brief_id == brief_id).order_by(Call.created_at.desc()).limit(1)
            )
        ).scalar_one_or_none()
        if call is not None and (
            call.status in UNANSWERED_STATUSES or call.analysis_status == AnalysisStatus.DONE
        ):
            scored = await session.execute(
                select(LeadScoreHistory.id)
                .where(LeadScoreHistory.lead_id == lead_id, LeadScoreHistory.call_id == call.id)
                .limit(1)
            )
            if scored.first() is None:
                return
    await review_now(lead_id, now=now)


async def switched_off(*, now: datetime) -> None:
    """The owner turned follow-up off: take back every recall that waits."""
    async with session_scope() as session:
        found = await session.execute(
            select(FollowUpRun.lead_id).where(FollowUpRun.status == FollowUpStatus.SCHEDULED).distinct()
        )
        lead_ids = sorted(found.scalars())
    for lead_id in lead_ids:
        await review_now(lead_id, now=now)


# --------------------------------------------------------------------------- #
#  Do not call
# --------------------------------------------------------------------------- #


async def consent_changed(phone: str, *, now: datetime) -> None:
    """``phone`` may no longer be called, or may be again: score its leads and stop
    their follow-up. For the current workspace, after that change was committed.

    Never raises: the change stands, and the gate goes by it."""
    try:
        await _consent_changed(phone, now=now)
    except Exception:  # noqa: BLE001
        logger.exception("the leads of a number were not updated after a change of its consent")


async def _consent_changed(phone: str, *, now: datetime) -> None:
    async with session_scope() as session:
        found = await session.execute(
            select(Lead.id)
            .join(Contact, Contact.id == Lead.contact_id)
            .where(Contact.phone_number == phone)
            .order_by(Lead.id)
        )
        lead_ids = list(found.scalars())
        policy = (await service.get_policy(session)).scoring
        for lead_id in lead_ids:
            lead = await service.lock(session, lead_id)
            await service.rescore(session, lead, policy, only_if_changed=True)
            await review(session, lead, now=now)
    for lead_id in lead_ids:
        await sweep(lead_id, now=now)


# --------------------------------------------------------------------------- #
#  The owner calls
# --------------------------------------------------------------------------- #


async def _manual(session: AsyncSession, lead: Lead) -> CallBrief | None:
    """A call the owner has planned and that is not over."""
    found = await session.execute(
        select(CallBrief)
        .where(
            CallBrief.lead_id == lead.id, CallBrief.created_by != ENGINE,
            CallBrief.status.not_in((*_TERMINAL, BriefStatus.DRAFT)),
            # One from before the lead changed is about to be cancelled.
            or_(CallBrief.status != BriefStatus.SCHEDULED, CallBrief.created_at >= (lead.halted_at or _EVER)),
        )
        .order_by(CallBrief.created_at.desc())
        .limit(1)
    )
    return found.scalar_one_or_none()


async def call_lead(
    session: AsyncSession, lead_id: str, *, at: datetime | None, note: str, now: datetime
) -> tuple[CallBrief, bool]:
    """Plan a call by the owner, now or ``at``; it takes the place of a waiting recall.

    While an earlier one is not over, that one is returned: a second click must not
    ring somebody twice. Commit, then :func:`sweep`.
    """
    lead = await service.lock(session, lead_id)
    contact = await require_scoped(session, Contact, lead.contact_id)
    if await calls.opted_out(session, contact):
        raise Refused("this person asked not to be called")
    if earlier := await _manual(session, lead):
        return earlier, False
    made = (
        await session.execute(
            select(func.count(CallBrief.id)).where(CallBrief.lead_id == lead.id, CallBrief.created_by != ENGINE)
        )
    ).scalar_one()
    workspace = await session.get(Workspace, require_tenant_scope().workspace_id)
    brief = await _recall(
        session, lead, contact, workspace, created_by="user", run_at=at, now=now,
        zone=_zone(contact, workspace),
        key=f"recall:{lead.id}:manual:{made + 1}", note=note,
    )
    run, waiting = await _waiting(session, lead)
    if run is not None and waiting is not None and waiting.status in _STOPPABLE:
        _supersede(lead, run, waiting)
    await session.flush()
    return brief, True


async def latest_run(session: AsyncSession, lead_id: str) -> FollowUpRun | None:
    found = select(FollowUpRun).where(FollowUpRun.lead_id == lead_id)
    return (
        await session.execute(found.order_by(FollowUpRun.updated_at.desc(), FollowUpRun.step.desc()).limit(1))
    ).scalar_one_or_none()
