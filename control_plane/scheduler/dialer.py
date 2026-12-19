"""The dialer: the one caller of ``telephony.place_call`` (ARCHITECTURE §5.2).

TEMPORARY(F2): calls arrive as ``call.dial`` jobs that ``launch()`` enqueues in
the transaction that creates the call. F2 claims due briefs instead.

A job may run twice; a call is dialled once. Its attempt row is created in the
same transaction as the gate's decision and ``brief_attempts.call_id`` is
unique, so a second run finds the attempt and leaves it to the reconciler.
"""

from __future__ import annotations

import logging
import os
import secrets
import uuid
from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs import lifecycle
from control_plane.compliance.gate import Decision, DialRequest, can_dial
from control_plane.compliance.permit import DialPermit, PermitInvalid
from control_plane.db.models import BriefAttempt, Call, CallBrief, Contact
from control_plane.db.session import session_scope
from control_plane.jobs import ClaimedJob, enqueue
from control_plane.scheduler.journal import DatabaseJournal, abandon
from control_plane.security.calltoken import mint_call_token
from control_plane.services.telephony import DialUnresolved, TelephonyError, build_room_name, place_call
from control_plane.tenancy.queries import get_scoped
from core.briefs.contract import AttemptState, BriefConstraints, BriefStatus
from core.briefs.plan import CallPlan
from core.config.enums import CallStatus, FinalSource
from core.utils.clock import Clock, system_clock

logger = logging.getLogger(__name__)

DIAL_JOB = "call.dial"
#: How long a dialer may hold an attempt before SIP is requested (§5.2).
LEASE_S = 90.0
#: A queued call older than this is not placed: the person who asked for it has
#: long stopped expecting it.
MAX_QUEUE_S = 3600.0

OWNER = f"dialer-{os.getpid()}-{secrets.token_hex(6)}"


async def run_dial_job(job: ClaimedJob) -> None:
    await dial_call(job.payload["call_id"])


async def dial_call(call_id: str, *, owner: str = OWNER, clock: Clock = system_clock) -> None:
    """Dial one queued call of the current workspace, if it still should be.

    Returns when the phone was answered or the attempt is over. Nothing raises
    for a call that failed: its row says why.
    """
    async with session_scope() as session:
        claimed = await _claim(session, call_id, owner=owner, clock=clock)
    if claimed is None:
        return
    permit, plan = claimed
    journal = DatabaseJournal(
        workspace_id=plan.workspace_id,
        call_id=call_id,
        attempt_id=plan.attempt_id or "",
        owner=owner,
        clock=clock,
    )
    try:
        await place_call(permit, plan, journal, clock=clock)
    except DialUnresolved as exc:
        logger.error("%s; waiting for the worker's report", exc)
    except (TelephonyError, PermitInvalid) as exc:
        logger.warning("call %s was not dialled: %s", call_id, exc)
        # No-op when the backend has done it already.
        await journal.mark_abandoned(str(exc))


async def _claim(
    session: AsyncSession, call_id: str, *, owner: str, clock: Clock
) -> tuple[DialPermit, CallPlan] | None:
    """Decide the dial and write the attempt, in one transaction (§5.2 TX1)."""
    now = clock.now()
    call, attempt, brief = await lifecycle.lock_call(session, call_id)
    if call is None or brief is None or attempt is not None:
        return None
    if call.status != CallStatus.QUEUED or not lifecycle.is_wanted(call, brief):
        return None

    async def refuse(reason: str, detail: str) -> None:
        logger.warning("call %s: %s", call.id, detail)
        await lifecycle.finalise(
            session,
            call.id,
            source=FinalSource.RECONCILED,
            status=CallStatus.FAILED,
            ended_reason=reason,
            error=detail,
            now=now,
        )

    if call.created_at < now - timedelta(seconds=MAX_QUEUE_S):
        await refuse("expired", "not dialled: it waited in the queue for too long")
        return None
    contact = await get_scoped(session, Contact, call.contact_id) if call.contact_id else None
    if contact is not None and contact.do_not_call:
        # Checked at launch as well; it may have been set while the call was queued.
        await refuse(lifecycle.BLOCKED, "not dialled: the contact is on the do-not-call list")
        return None

    attempt = BriefAttempt(
        id=str(uuid.uuid4()),
        workspace_id=call.workspace_id,
        brief_id=brief.id,
        attempt_no=brief.attempts_made + 1,
        call_id=call.id,
        state=AttemptState.CLAIMED,
        lease_owner=owner,
        lease_until=now + timedelta(seconds=LEASE_S),
    )
    session.add(attempt)
    brief.attempts_made += 1
    brief.status = BriefStatus.DIALING
    await session.flush()
    call.attempt_id = attempt.id

    plan = CallPlan.model_validate({**call.call_metadata["plan"], "attempt_id": attempt.id})
    decision = await _ask_gate(session, call, brief, attempt, contact, plan, clock)
    attempt.audit_id = decision.audit_id
    if not decision.allowed or decision.permit is None:
        if decision.verdict == "defer" and await _try_later(session, call, attempt, brief, decision):
            return None
        reasons = ", ".join(decision.reasons) or decision.verdict
        reason = "deferred" if decision.verdict == "defer" else lifecycle.BLOCKED
        await abandon(session, call, attempt, reason, clock=clock)
        call.error = f"blocked by the compliance gate: {reasons}"
        logger.warning("call %s: %s", call.id, call.error)
        return None

    token, call.call_token_hash = mint_call_token()
    attempt.permit_nonce = decision.permit.nonce
    attempt.effective_purpose = decision.effective_purpose
    _apply(decision, plan)
    call.call_metadata = {**call.call_metadata, "plan": plan.model_dump(mode="json")}
    call.status = CallStatus.DIALING
    call.started_at = now
    call.room_name = build_room_name(call.id)
    plan.call_token = token
    return decision.permit, plan


def _apply(decision: Decision, plan: CallPlan) -> None:
    """The call runs as it was allowed: for how long, and from which number."""
    plan.purpose = decision.effective_purpose or plan.purpose
    plan.max_duration_s = min(plan.max_duration_s, decision.max_duration_s or 0)
    plan.agent_config = {**plan.agent_config, "max_call_duration_s": plan.max_duration_s}
    plan.caller_id_number_id = decision.caller_id_number_id
    plan.caller_id_e164 = decision.caller_id_e164
    plan.outbound_trunk_id = decision.outbound_trunk_id


async def _try_later(
    session: AsyncSession, call: Call, attempt: BriefAttempt, brief: CallBrief, decision: Decision
) -> bool:
    """TEMPORARY(F2): queue the call again, as if it had not been looked at.

    False when its time would come only after it has expired.
    """
    retry_at = decision.retry_at
    if retry_at is None or retry_at >= call.created_at + timedelta(seconds=MAX_QUEUE_S):
        return False
    call.attempt_id = None
    brief.attempts_made -= 1
    await session.delete(attempt)
    await session.flush()
    await enqueue(
        session,
        DIAL_JOB,
        {"call_id": call.id},
        key=f"dial:{call.id}:{retry_at.timestamp():.0f}:{decision.audit_id}",
        run_at=retry_at,
    )
    logger.info("call %s: not before %s (%s)", call.id, retry_at.isoformat(), ", ".join(decision.reasons))
    return True


async def _ask_gate(
    session: AsyncSession,
    call: Call,
    brief: CallBrief,
    attempt: BriefAttempt,
    contact: Contact | None,
    plan: CallPlan,
    clock: Clock,
) -> Decision:
    constraints = BriefConstraints.model_validate((brief.spec or {}).get("constraints") or {})
    return await can_dial(
        session,
        DialRequest(
            call_id=call.id,
            attempt_id=attempt.id,
            phone=call.phone_number or "",
            caller_id_number_id=plan.caller_id_number_id,
            requested_purpose=brief.requested_purpose,
            self_demo=brief.self_demo,
            workspace_id=call.workspace_id,
            user_id=brief.user_id,
            agent_id=call.agent_id,
            brief_id=brief.id,
            contact_id=call.contact_id,
            actor="api:legacy_launch",
            is_admin_actor=False,
            recipient_tz=(contact.timezone if contact else None) or brief.target_timezone,
            disclose_ai=constraints.disclose_ai,
            window=None,
            now=clock.now(),
            kind=brief.kind,
            preset=brief.preset,
            max_duration_s=plan.max_duration_s,
        ),
    )


__all__ = ["DIAL_JOB", "dial_call", "run_dial_job"]
