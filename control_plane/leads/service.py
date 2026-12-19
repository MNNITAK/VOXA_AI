"""Leads: created by calls, scored after each, changed by the owner (§11.2 B3).

A lead's row is locked before it is changed, so a call, a change of weights and
the owner never work from the same old values. Nothing here dials.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from datetime import datetime
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Call, Contact, Lead, LeadPolicy, LeadScoreHistory, Workspace
from control_plane.events.outbox import emit
from control_plane.events.types import EventType
from control_plane.leads import calls, scoring
from control_plane.leads.schemas import LeadPolicyIO, LeadSignals, ScoringPolicy
from control_plane.tenancy.queries import get_scoped, require_scoped
from control_plane.tenancy.scope import require_tenant_scope
from core.briefs.outcome import UNANSWERED_STATUSES
from core.config.enums import AnalysisStatus, CallOutcome, FollowUpState, LeadStage
from core.utils.clock import system_clock

logger = logging.getLogger(__name__)

_FORWARD = (LeadStage.NEW, LeadStage.CONTACTED, LeadStage.QUALIFIED, LeadStage.BOOKED, LeadStage.WON)
CLOSED = (LeadStage.WON, LeadStage.LOST)
#: Automatic calls end with these.
DONE = (LeadStage.BOOKED, *CLOSED)
_NOBODY_THERE = (CallOutcome.VOICEMAIL, CallOutcome.UNREACHABLE)


# -- policy -------------------------------------------------------------------


async def get_policy(session: AsyncSession, *, hold: bool = False) -> LeadPolicyIO:
    """As stored now. ``hold``: a change of it waits until this transaction is over."""
    query = select(LeadPolicy).limit(1).execution_options(populate_existing=True)
    row = (await session.execute(query.with_for_update(read=True) if hold else query)).scalar_one_or_none()
    return LeadPolicyIO(scoring=row.scoring, followup=row.followup) if row else LeadPolicyIO()  # type: ignore[arg-type]


async def set_policy(session: AsyncSession, policy: LeadPolicyIO) -> LeadPolicyIO:
    """Store it. Returns the one before."""
    before = await get_policy(session)
    values = policy.model_dump(mode="json")
    statement = pg_insert(LeadPolicy).values(workspace_id=require_tenant_scope().workspace_id, **values)
    await session.execute(
        statement.on_conflict_do_update(
            constraint="uq_lead_policy_workspace", set_={**values, "updated_at": system_clock.now()}
        )
    )
    return before


# -- finding and creating -----------------------------------------------------


async def lock(session: AsyncSession, lead_id: str) -> Lead:
    return await require_scoped(session, Lead, lead_id, for_update=True)


async def ensure(
    session: AsyncSession, contact: Contact, *, source: str, demo: bool = False, announce: bool = True
) -> tuple[Lead, bool]:
    """The contact's lead, locked, and whether it is new."""
    workspace_id = require_tenant_scope().workspace_id
    workspace = await session.get(Workspace, workspace_id)
    created = (
        await session.execute(
            pg_insert(Lead)
            .values(
                workspace_id=workspace_id, contact_id=contact.id, is_demo=demo, source=source,
                assigned_user_id=workspace.owner_user_id if workspace else None,
            )
            .on_conflict_do_nothing(constraint="uq_lead_contact")
            .returning(Lead.id)
        )
    ).scalar_one_or_none()
    lead = (
        await session.execute(
            select(Lead)
            .where(Lead.contact_id == contact.id, Lead.is_demo.is_(demo))
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).scalar_one()
    if created and announce:
        await _emit(session, EventType.LEAD_CREATED, lead, source=source)
    return lead, created is not None


async def _emit(session: AsyncSession, type: EventType, lead: Lead, **more: Any) -> None:
    await emit(
        session,
        type,
        subject_type="lead",
        subject_id=lead.id,
        payload={
            "lead_id": lead.id, "contact_id": lead.contact_id, "stage": str(lead.stage),
            "is_demo": lead.is_demo, **more,
        },
        occurred_at=system_clock.now(),
    )


# -- scoring ------------------------------------------------------------------


def signals_of(lead: Lead) -> LeadSignals:
    return LeadSignals.model_validate(lead.signals or {})


async def _facts(session: AsyncSession, lead: Lead, signals: LeadSignals) -> scoring.LeadFacts:
    contact = await require_scoped(session, Contact, lead.contact_id)
    return scoring.LeadFacts(
        opted_out=await calls.opted_out(session, contact),
        # A booking stands until the customer, or the owner, takes it back.
        booked=signals.booked
        or lead.stage == LeadStage.WON
        or (lead.stage == LeadStage.BOOKED and not signals.not_interested),
        no_answer_streak=lead.no_answer_streak,
    )


async def rescore(
    session: AsyncSession,
    lead: Lead,
    policy: ScoringPolicy,
    *,
    call: Call | None = None,
    action: str = "",
    keep_action: bool = False,
    only_if_changed: bool = False,
    announce: bool = True,
    said_again: bool = False,
) -> None:
    """Score a locked lead from its signals and write down why.

    ``said_again``: a new conversation ended with a booking or a refusal, the first or not.

    ``action``: the next step agreed in the conversation, which beats the general one.
    """
    signals = signals_of(lead)
    facts = await _facts(session, lead, signals)
    result = scoring.score(signals, facts, policy)
    previous, why = lead.score, scoring.explain(signals, facts, result)
    if facts.opted_out or facts.booked or signals.not_interested:
        stop_followups(lead, again=said_again)
    if only_if_changed and (previous, lead.temperature, lead.why) == (result.score, result.temperature, why):
        return

    if keep_action:
        latest = (await breakdowns(session, [lead.id])).get(lead.id, {})
        if latest.get("next") is None:
            action = lead.next_action or ""
    step = None if action and not facts.opted_out else scoring.next_step(signals, facts, result)
    now = system_clock.now()
    lead.score, lead.temperature = result.score, result.temperature
    lead.why = why
    lead.next_action = scoring.step_text(step, signals) if step else action[:1_000]
    lead.scored_at = now
    session.add(
        LeadScoreHistory(
            lead_id=lead.id, created_at=now,
            call_id=call.id if call else None, analysis_rev=call.analysis_rev if call else None,
            score=result.score, previous_score=previous, temperature=result.temperature,
            why=lead.why, next_action=lead.next_action, signals=lead.signals,
            breakdown=scoring.breakdown(signals, facts, result, step),
        )
    )
    await session.flush()
    if announce:
        await _emit(
            session, EventType.LEAD_SCORED, lead,
            call_id=call.id if call else None, score=result.score, previous_score=previous,
            temperature=str(result.temperature), why=lead.why, next_action=lead.next_action,
        )


def stop_followups(lead: Lead, *, again: bool = False) -> None:
    """``again``: there is a new reason, so it also ends what the owner planned since the last."""
    if again or lead.followup_state != FollowUpState.STOPPED:
        lead.halted_at = system_clock.now()
    lead.followup_state, lead.next_followup_at = FollowUpState.STOPPED, None


def pause_followups(lead: Lead) -> None:
    lead.followup_state, lead.next_followup_at = FollowUpState.PAUSED, None
    lead.halted_at = system_clock.now()


async def breakdowns(session: AsyncSession, lead_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
    """The latest breakdown of each."""
    latest = (
        select(func.max(LeadScoreHistory.id))
        .where(LeadScoreHistory.lead_id.in_(list(lead_ids)))
        .group_by(LeadScoreHistory.lead_id)
    )
    rows = await session.execute(
        select(LeadScoreHistory.lead_id, LeadScoreHistory.breakdown).where(LeadScoreHistory.id.in_(latest))
    )
    return {lead_id: found or {} for lead_id, found in rows}


# -- from calls ---------------------------------------------------------------


async def record_call(session: AsyncSession, call: Call) -> Lead | None:
    """Fold a finished call into its lead. Once per revision of its analysis."""
    if not call.contact_id or (reason := await calls.excluded(session, call)):
        logger.debug("call %s makes no lead: %s", call.id, "nobody known" if not call.contact_id else reason)
        return None
    contact = await get_scoped(session, Contact, call.contact_id)
    if contact is None:
        return None
    lead, _ = await ensure(session, contact, source="call", demo=await calls.is_demo(session, call))

    revisions = set(
        (
            await session.execute(
                select(LeadScoreHistory.analysis_rev).where(
                    LeadScoreHistory.lead_id == lead.id, LeadScoreHistory.call_id == call.id
                )
            )
        ).scalars()
    )
    if call.analysis_rev in revisions:
        return lead

    ended_at = call.ended_at or system_clock.now()
    # Analyses may finish in another order than the calls did.
    latest = lead.last_call_id == call.id or lead.last_interaction_at is None or ended_at >= lead.last_interaction_at
    if latest:
        lead.last_call_id, lead.last_interaction_at = call.id, ended_at
        lead.agent_id = call.agent_id or lead.agent_id

    unanswered = call.status in UNANSWERED_STATUSES
    if not unanswered and call.analysis_status != AnalysisStatus.DONE:
        return lead  # scored when the analysis is there

    # With its first score, which is stored: other calls may end or be scored in between.
    if not revisions:
        lead.interactions += 1
    action, said = "", False
    if unanswered or call.outcome in _NOBODY_THERE:
        if latest and not revisions:
            lead.no_answer_streak += 1
    else:
        known, new = signals_of(lead), calls.heard(call)
        lead.signals = (calls.merge(known, new) if latest else calls.merge(new, known)).model_dump()
        if latest:
            said = not revisions and (new.not_interested or new.booked)
            lead.no_answer_streak = 0
            action = str((call.extracted or {}).get("follow_up") or "")
        _move_forward(lead, _stage_after(call, new))
    await rescore(session, lead, (await get_policy(session)).scoring, call=call, action=action, said_again=said)
    return lead


def _stage_after(call: Call, signals: LeadSignals) -> LeadStage:
    if signals.booked:
        return LeadStage.BOOKED
    if call.outcome in (CallOutcome.GOAL_ACHIEVED, CallOutcome.TRANSFERRED_TO_HUMAN):
        return LeadStage.QUALIFIED
    return LeadStage.CONTACTED


def _move_forward(lead: Lead, stage: LeadStage) -> None:
    """Calls never take back what the owner decided."""
    if lead.stage not in CLOSED and _FORWARD.index(stage) > _FORWARD.index(LeadStage(lead.stage)):
        lead.stage = stage


# -- by the owner -------------------------------------------------------------


def set_stage(lead: Lead, stage: LeadStage, *, reason: str = "", now: datetime) -> bool:
    """The owner moves a lead, in any direction. False if it was there already."""
    if stage == LeadStage.LOST and reason:
        lead.lost_reason = reason
    if lead.stage == stage:
        return False
    was_done = lead.stage in DONE
    lead.stage = stage
    lead.closed_at = now if stage in CLOSED else None
    if stage != LeadStage.LOST:
        lead.lost_reason = None
    if stage in DONE:
        stop_followups(lead, again=True)
    elif was_done:
        # Reopened, but nobody is called again until the owner says so.
        lead.followup_state = FollowUpState.PAUSED
    if stage not in (LeadStage.BOOKED, LeadStage.WON) and (lead.signals or {}).get("booked"):
        lead.signals = {**lead.signals, "booked": False}
    return True


async def stage_changed(
    session: AsyncSession, lead: Lead, policy: ScoringPolicy, *, announce: bool = True
) -> None:
    """Bookings count for the score, so it follows."""
    if lead.scored_at is not None or lead.stage in (LeadStage.BOOKED, LeadStage.WON):
        await rescore(session, lead, policy, announce=announce, only_if_changed=True)


async def updated(session: AsyncSession, lead: Lead, changes: dict[str, Any]) -> None:
    await _emit(session, EventType.LEAD_UPDATED, lead, changes=changes)


async def rescore_open(session: AsyncSession, after: str, *, limit: int = 200) -> str | None:
    """Score the next open leads again after a change of weights. The last id, or None at the end."""
    policy = (await get_policy(session)).scoring
    leads = (
        await session.execute(
            select(Lead)
            .where(Lead.id > after, Lead.scored_at.is_not(None), Lead.stage.not_in(CLOSED))
            .order_by(Lead.id)
            .limit(limit)
            .with_for_update()
        )
    ).scalars().all()
    for lead in leads:
        # Not announced: the customer did nothing.
        await rescore(session, lead, policy, keep_action=True, only_if_changed=True, announce=False)
    return leads[-1].id if len(leads) == limit else None
