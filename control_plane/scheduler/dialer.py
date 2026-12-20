"""The dialer: the one caller of ``telephony.place_call`` (ARCHITECTURE §5.2).

A call is an attempt of a brief, or a verification call. A due brief is found by the
loop, or named by :func:`fire_now`; both go through :func:`claim_brief`, which
decides in one transaction and under the same locks:

1. take the global, workspace and phone locks, then lock the rows;
2. look at the brief again: still scheduled, wanted, in time, and a line free;
3. ask the compliance gate;
4. on *allow* write the attempt, the call and ``dialing``, and commit.

Only then is the phone dialled, with every step journalled. A brief that is
``dialing`` is never claimed, and a claim is never dialled twice, so a crash
costs at most the attempt; the reconciler puts the brief back.

A verification call (:func:`fire_verification`) takes the same steps without a
brief. Nothing puts it back: the user asks for another one.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Literal

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs import lifecycle, settle
from control_plane.briefs.compile import CannotCompile, caller_id_for, plan_for, unreadable
from control_plane.briefs.lists import in_a_list, same_list
from control_plane.briefs.service import BRIEF_DUE
from control_plane.compliance.gate import DAILY_LIMITS, Decision, DialRequest, ReasonCode, can_dial
from control_plane.compliance.permit import DialPermit, PermitInvalid
from control_plane.db.listen import listen
from control_plane.db.locks import lock_for_dial
from control_plane.db.models import BriefAttempt, Call, CallBrief, Campaign, Contact, PhoneNumber, UserPhone
from control_plane.db.session import session_scope
from control_plane.events.outbox import emit
from control_plane.events.types import EventType
from control_plane.leads import followup
from control_plane.metering.lines import free_lines
from control_plane.scheduler.claim import DueBrief, due_briefs
from control_plane.scheduler.journal import DatabaseJournal, abandon
from control_plane.security import ratelimit
from control_plane.security.calltoken import mint_call_token
from control_plane.services.telephony import (
    DialUnresolved,
    TelephonyError,
    build_room_name,
    new_call_id,
    place_call,
)
from control_plane.tenancy.queries import NotFound, get_scoped
from control_plane.tenancy.scope import require_tenant_scope, with_scope
from control_plane.verification import service as verification
from core.briefs.contract import (
    LAUNCHED,
    PERSONAL_KINDS,
    AttemptState,
    BriefConstraints,
    BriefEvent,
    BriefStatus,
    Purpose,
    next_brief_status,
)
from core.briefs.plan import CallPlan
from core.briefs.schedule import into_window
from core.config.enums import CallDirection, CallStatus, FinalSource
from core.config.settings import get_settings
from core.utils.clock import Clock, system_clock

logger = logging.getLogger(__name__)

#: How long a dialer may hold an attempt before SIP is requested (§5.2).
LEASE_S = 90.0
POLL_S = 1.0
#: How late a brief may still be dialled, e.g. after an outage (§5.3).
GRACE_PERSONAL_S = settle.PERSONAL_GRACE_S
GRACE_S = 6 * 3600.0
#: Nobody expects a call they asked for an hour ago.
GRACE_LAUNCHED_S = 3600.0
#: How long limits may put off a call that has no end date. The longest of them, calls
#: to one person in 7 days, has passed by then; a budget of 0 never does.
DEFER_MAX_S = 8 * 24 * 3600.0
#: When the gate defers without saying until when.
DEFER_S = 30.0
#: A wake-up waits for a free line in short steps.
DEFER_PERSONAL_S = 5.0
#: After an error in our own code or the database.
ERROR_DELAY_S = 60.0
SHUTDOWN_S = 8.0

#: Deferrals that will not pass within minutes. A wake-up that hits one fails at
#: once, so that its owner can be told while it still matters (§6.7).
_TELL_OWNER = frozenset({
    ReasonCode.DIALING_PAUSED, ReasonCode.GLOBAL_POOL_EXHAUSTED, ReasonCode.USER_CAP_CALLS,
    ReasonCode.USER_CAP_MINUTES, ReasonCode.USER_CAP_USD, ReasonCode.SELF_CAP,
})

OWNER = f"dialer-{os.getpid()}-{secrets.token_hex(6)}"

ClaimStatus = Literal["dialing", "deferred", "failed", "full", "skipped"]


@dataclass(frozen=True)
class Claim:
    """What :func:`claim_brief` decided.

    ``full``: every line is busy; the brief stays due. ``skipped``: there was
    nothing to do, e.g. it is dialling already, paused or over.
    """

    status: ClaimStatus
    #: Empty for a verification call.
    brief_id: str
    call_id: str | None = None
    #: Gate codes, or why the brief failed.
    reasons: tuple[str, ...] = ()
    retry_at: datetime | None = None
    permit: DialPermit | None = field(default=None, repr=False)
    plan: CallPlan | None = field(default=None, repr=False)


class _NotPersonal(Exception):
    """The gate says the target is not the user's own phone, and only a reserved
    line is free. Undoes the claim."""

    def __init__(self, purpose: Purpose) -> None:
        self.purpose = purpose


# --------------------------------------------------------------------------- #
#  Claim
# --------------------------------------------------------------------------- #


async def claim_brief(
    brief_id: str, *, due_only: bool = True, owner: str = OWNER, clock: Clock = system_clock
) -> Claim:
    """Decide one brief of the current workspace, in one transaction (§5.2 TX1).

    ``due_only=False`` is a person saying "now": the schedule, the brief's own
    window and the grace period do not apply. The gate always does.
    """
    try:
        async with session_scope() as session:
            return await _claim(session, brief_id, due_only=due_only, owner=owner, clock=clock)
    except _NotPersonal as exc:
        async with session_scope() as session:
            brief = await get_scoped(session, CallBrief, brief_id, for_update=True)
            if brief is not None and brief.status == BriefStatus.SCHEDULED:
                brief.requested_purpose = exc.purpose
        return Claim("full", brief_id)
    except (CannotCompile, ValidationError) as exc:
        code = exc.code if isinstance(exc, CannotCompile) else "INVALID_BRIEF"
        detail = str(exc) if isinstance(exc, CannotCompile) else unreadable(exc)
        logger.error("brief %s: %s: %s", brief_id, code, detail)
        async with session_scope() as session:
            call = await _waiting_call(session, brief_id)
            brief = await get_scoped(session, CallBrief, brief_id, for_update=True)
            if brief is None or brief.status != BriefStatus.SCHEDULED:
                return Claim("skipped", brief_id)
            return await _fail(session, brief, call, code, f"not dialled: {detail}"[:500], now=clock.now())


async def _waiting_call(session: AsyncSession, brief_id: str) -> Call | None:
    """The call that ``launch()`` made for its brief, locked."""
    call_id = (
        await session.execute(
            select(Call.id).where(
                Call.brief_id == brief_id,
                Call.attempt_id.is_(None),
                Call.final_source == FinalSource.NONE,
            )
        )
    ).scalar_one_or_none()
    return await get_scoped(session, Call, call_id, for_update=True) if call_id else None


async def _claim(
    session: AsyncSession, brief_id: str, *, due_only: bool, owner: str, clock: Clock
) -> Claim:
    skipped = Claim("skipped", brief_id)
    phone = (
        await session.execute(select(CallBrief.target_phone).where(CallBrief.id == brief_id))
    ).scalar_one_or_none()
    if phone is None:
        return skipped
    await lock_for_dial(session, workspace_id=require_tenant_scope().workspace_id, phone=phone)

    call = await _waiting_call(session, brief_id)
    brief = await get_scoped(session, CallBrief, brief_id, for_update=True)
    now = clock.now()
    if (
        brief is None
        or brief.status != BriefStatus.SCHEDULED
        or brief.paused_at is not None
        or brief.cancelled_at is not None
        or brief.is_series
        or brief.target_phone != phone  # edited while we waited for the locks
        or (due_only and (brief.next_attempt_at is None or brief.next_attempt_at > now))
        or await _being_dialled(session, brief)
    ):
        return skipped
    lead = await followup.recheck(session, brief, now=now, by_hand=not due_only)
    if lead is not None and lead[1] is not None:
        return await _defer(session, brief, lead[1], (lead[0],), now=now, due_only=due_only, call=call)
    if stopped := await _stopped_by_series(session, brief) or (lead and lead[0]):
        brief.status = next_brief_status(brief.status, BriefEvent.CANCEL)
        brief.cancelled_at = brief.completed_at = now
        brief.next_attempt_at, brief.failure_reason = None, stopped
        await settle.announce(session, EventType.BRIEF_CANCELLED, brief, now=now)
        return skipped
    if brief.created_by == LAUNCHED and (call is None or not lifecycle.is_wanted(call, brief)):
        return await _fail(session, brief, None, "CALL_GONE", "its call was deleted", now=now)

    if settle.has_lapsed(brief, now):
        return await _fail(session, brief, call, "EXPIRED", "not dialled: it expired", now=now)
    if due_only:
        if now - _due_since(brief) > timedelta(seconds=_grace(brief, call)):
            return await _fail(
                session, brief, call, "MISSED", "not dialled: it waited in the queue for too long", now=now
            )
        if (opens := _window_opens(brief, now)) > now:
            return await _defer(session, brief, opens, (), now=now, due_only=True)

    personal = settle.is_personal(brief)
    lines = await free_lines(session)
    if not lines.free(personal=personal):
        brief.failing_since = None
        return Claim("full", brief_id)

    contact = await get_scoped(session, Contact, brief.contact_id) if brief.contact_id else None
    if contact is not None and contact.do_not_call:
        # Checked when the brief was made as well; it may have been set since.
        return await _fail(
            session, brief, call, ReasonCode.ON_DNC, "not dialled: the contact is on the do-not-call list",
            now=now, ended_reason=lifecycle.BLOCKED,
        )

    new_call = call is None
    call = call or _call_for(session, brief)
    caller_id = await caller_id_for(session, brief)
    attempt = BriefAttempt(
        id=str(uuid.uuid4()),
        workspace_id=brief.workspace_id,
        brief_id=brief.id,
        attempt_no=await _next_attempt_no(session, brief),
        call_id=call.id,
        state=AttemptState.CLAIMED,
        lease_owner=owner,
        lease_until=now + timedelta(seconds=LEASE_S),
    )
    session.add(attempt)
    await session.flush()
    call.attempt_id, call.attempt = attempt.id, max(call.attempt or 1, attempt.attempt_no)
    await session.flush()

    decision = await can_dial(session, _request(brief, call, attempt, contact, caller_id, now))
    attempt.audit_id = decision.audit_id
    reasons = tuple(str(reason) for reason in decision.reasons)
    if decision.verdict == "defer":
        call.attempt_id = None
        await session.flush()
        await session.delete(attempt)
        await session.flush()
        if new_call:
            await session.delete(call)
            call = None
        if brief.kind in PERSONAL_KINDS and _TELL_OWNER & set(decision.reasons):
            return await _fail(
                session, brief, call, reasons[0], f"not dialled: {', '.join(reasons)}", now=now
            )
        until = decision.retry_at or now + timedelta(seconds=DEFER_S)
        early = not due_only and brief.next_attempt_at is not None and brief.next_attempt_at > now
        if (used_up := [str(r) for r in decision.reasons if r in DAILY_LIMITS]) and not early:
            # The limits start again at midnight, which is no time to ring. A list, or a
            # call with hours of its own, goes on in the morning; any other was meant for now.
            listed = in_a_list(brief)
            if not listed and settle.schedule_of(brief).window is None:
                return await _fail(
                    session, brief, call, used_up[0], f"not called: daily limit reached ({', '.join(used_up)})",
                    now=now,
                )
            until = settle.next_day(brief, until)
            waiting = await _waiting_in_list(session, brief, until) if listed else 0
            claim = await _defer(session, brief, until, reasons, now=now, due_only=due_only, call=call)
            if listed and claim.status == "deferred":
                await _tell_of_list(session, brief, used_up, waiting, until, now=now)
            return claim
        if personal and set(decision.reasons) == {ReasonCode.CONCURRENCY}:
            until = min(until, now + timedelta(seconds=DEFER_PERSONAL_S))
        return await _defer(session, brief, until, reasons, now=now, due_only=due_only, call=call)
    if not decision.allowed or decision.permit is None:
        return await _blocked(session, brief, call, attempt, decision, clock)

    purpose: Purpose = decision.effective_purpose or brief.requested_purpose or "service"
    if personal and purpose != "personal_self" and not lines.free(personal=False):
        raise _NotPersonal(purpose)
    if purpose == "personal_self":  # the tools on offer depend on who is called
        call.principal_user_id = brief.user_id
    plan = await plan_for(session, call, attempt, brief, contact, caller_id, purpose=purpose)
    _apply(decision, plan)
    call.call_metadata = {**call.call_metadata, "plan": plan.model_dump(mode="json")}
    token, call.call_token_hash = mint_call_token()
    plan.call_token = token
    call.status = CallStatus.DIALING
    call.started_at = now
    call.room_name = build_room_name(call.id)
    call.principal = plan.principal
    await followup.count(session, brief)
    attempt.permit_nonce = decision.permit.nonce
    attempt.effective_purpose = purpose
    brief.status = next_brief_status(brief.status, BriefEvent.CLAIM_ALLOW)
    brief.attempts_made += 1
    # Should this try not reach the phone, the next one is for the same moment.
    due_since = (_due_since(brief) if due_only else now) if brief.kind in PERSONAL_KINDS else None
    brief.next_attempt_at, brief.deferred_since, brief.failing_since = None, due_since, None
    await settle.announce(
        session, EventType.BRIEF_DIALING, brief, now=now, call_id=call.id, attempt=attempt.attempt_no
    )
    return Claim("dialing", brief.id, call.id, permit=decision.permit, plan=plan)


def _apply(decision: Decision, plan: CallPlan) -> None:
    """The call runs as it was allowed: for how long, and from which number."""
    plan.purpose = decision.effective_purpose or plan.purpose
    plan.max_duration_s = min(plan.max_duration_s, decision.max_duration_s or 0)
    plan.agent_config = {**plan.agent_config, "max_call_duration_s": plan.max_duration_s}
    plan.caller_id_number_id = decision.caller_id_number_id
    plan.caller_id_e164 = decision.caller_id_e164
    plan.outbound_trunk_id = decision.outbound_trunk_id


async def _being_dialled(session: AsyncSession, brief: CallBrief) -> bool:
    """Whether an earlier attempt could still ring. The status should say so as well.

    Once its call has ended, the journal lets no attempt reach SIP."""
    live = (AttemptState.CLAIMED, AttemptState.DISPATCHING, AttemptState.DISPATCHED,
            AttemptState.SIP_REQUESTED, AttemptState.ANSWERED)
    found = await session.execute(
        select(BriefAttempt.id)
        .join(Call, Call.id == BriefAttempt.call_id)
        .where(
            BriefAttempt.brief_id == brief.id,
            BriefAttempt.state.in_(live),
            Call.final_source == FinalSource.NONE,
        )
        .limit(1)
    )
    return found.scalar_one_or_none() is not None


async def _stopped_by_series(session: AsyncSession, brief: CallBrief) -> str | None:
    """Occurrences that come due while their series is paused are skipped."""
    key = brief.idempotency_key or ""
    if not brief.parent_brief_id or not key.startswith(f"occ:{brief.parent_brief_id}:"):
        return None
    series = await get_scoped(session, CallBrief, brief.parent_brief_id)
    if series is None or series.cancelled_at is not None:
        return "SERIES_CANCELLED"
    return "SERIES_PAUSED" if series.paused_at is not None else None


def _due_since(brief: CallBrief) -> datetime:
    """Deferrals move other briefs for good reason, to the next morning perhaps.
    A wake-up is for one moment, so its grace counts from there."""
    assert brief.next_attempt_at is not None
    if brief.kind in PERSONAL_KINDS and brief.deferred_since is not None:
        # Unless somebody asked for it again meanwhile (run now, a new time).
        return max(brief.deferred_since, brief.run_at or brief.deferred_since)
    return brief.next_attempt_at


def _grace(brief: CallBrief, call: Call | None) -> float:
    if brief.kind in PERSONAL_KINDS or settle.is_personal(brief):
        return GRACE_PERSONAL_S
    if brief.created_by == LAUNCHED and call is not None and call.scheduled_at is None:
        return GRACE_LAUNCHED_S
    return GRACE_S


def _window_opens(brief: CallBrief, now: datetime) -> datetime:
    schedule = settle.schedule_of(brief)
    if schedule.window is None:
        return now
    return into_window(now, schedule.window.start, schedule.window.end, schedule.timezone)


def _call_for(session: AsyncSession, brief: CallBrief) -> Call:
    call = Call(
        id=new_call_id(),
        workspace_id=brief.workspace_id,
        agent_id=brief.agent_id,
        campaign_id=brief.campaign_id,
        contact_id=brief.contact_id,
        brief_id=brief.id,
        direction=CallDirection.OUTBOUND,
        phone_number=brief.target_phone,
        status=CallStatus.QUEUED,
        variables=dict(((brief.spec or {}).get("context") or {}).get("facts") or {}),
        call_metadata={},
    )
    session.add(call)
    return call


async def _next_attempt_no(session: AsyncSession, brief: CallBrief) -> int:
    """Not ``attempts_made``, which leaves out attempts that never rang."""
    last = await session.execute(
        select(func.max(BriefAttempt.attempt_no)).where(BriefAttempt.brief_id == brief.id)
    )
    return (last.scalar_one() or 0) + 1


def _request(
    brief: CallBrief,
    call: Call,
    attempt: BriefAttempt,
    contact: Contact | None,
    caller_id: PhoneNumber | None,
    now: datetime,
) -> DialRequest:
    constraints = BriefConstraints.model_validate((brief.spec or {}).get("constraints") or {})
    schedule = settle.schedule_of(brief)
    recipient_tz = (contact.timezone if contact else None) or brief.target_timezone
    window = schedule.window
    if window is not None and recipient_tz not in (None, schedule.timezone):
        window = None  # the gate reads it in the recipient's zone; _window_opens() has applied it
    return DialRequest(
        call_id=call.id,
        attempt_id=attempt.id,
        phone=brief.target_phone,
        caller_id_number_id=caller_id.id if caller_id else None,
        requested_purpose=brief.requested_purpose,
        self_demo=brief.self_demo,
        workspace_id=brief.workspace_id,
        user_id=brief.user_id,
        agent_id=brief.agent_id,
        brief_id=brief.id,
        contact_id=brief.contact_id,
        actor=f"user:{brief.user_id}" if brief.user_id else brief.created_by,
        is_admin_actor=brief.created_by == "admin",
        recipient_tz=recipient_tz,
        disclose_ai=constraints.disclose_ai,
        window=(window.start, window.end) if window else None,
        now=now,
        kind=brief.kind,
        preset=brief.preset,
        max_duration_s=min(constraints.max_duration_s, get_settings().max_call_seconds),
    )


async def _waiting_in_list(session: AsyncSession, brief: CallBrief, until: datetime) -> int:
    """How many calls of its list were still to be made before ``until``, this one included."""
    found = await session.execute(
        select(func.count(CallBrief.id)).where(
            *same_list(brief), CallBrief.status == BriefStatus.SCHEDULED, CallBrief.paused_at.is_(None),
            CallBrief.next_attempt_at < until,
        )
    )
    return found.scalar_one()


async def _tell_of_list(
    session: AsyncSession, brief: CallBrief, codes: list[str], waiting: int, until: datetime, *, now: datetime
) -> None:
    """Once a day for a list, with the first of its calls: the others meet the same limit."""
    key = f"list_limit:{brief.workspace_id}:{brief.campaign_id or 'batch'}"
    if not await ratelimit.hit(session, key, limit=1, window_s=ratelimit.DAY_S, now=now):
        return
    name = None
    if brief.campaign_id:
        name = (
            await session.execute(select(Campaign.name).where(Campaign.id == brief.campaign_id))
        ).scalar_one_or_none()
    await emit(
        session, EventType.USAGE_CAP_REACHED, subject_type="brief", subject_id=brief.id, occurred_at=now,
        payload={
            "reasons": codes, "campaign_id": brief.campaign_id, "list": name, "count": waiting,
            "at": now.isoformat(), "continues_at": until.isoformat(), "tz": brief.target_timezone or brief.tz,
        },
    )


async def _defer(
    session: AsyncSession,
    brief: CallBrief,
    until: datetime,
    reasons: tuple[str, ...],
    *,
    now: datetime,
    due_only: bool,
    call: Call | None = None,
) -> Claim:
    until = max(until, now + timedelta(seconds=1))
    planned = brief.next_attempt_at
    if not due_only and planned is not None and planned > now:
        # Asked for early and refused for now: the plan stands.
        return Claim("deferred", brief.id, reasons=reasons, retry_at=until)
    since = brief.deferred_since or planned or now
    if brief.kind in PERSONAL_KINDS and until - since > timedelta(seconds=GRACE_PERSONAL_S):
        return await _fail(
            session, brief, call, reasons[0] if reasons else "OUTSIDE_WINDOW",
            f"not dialled: {', '.join(reasons) or 'outside its window'}", now=now,
        )
    if settle.has_lapsed(brief, until):
        return await _fail(session, brief, call, "EXPIRED", "not dialled: it expired", now=now)
    if reasons and now - max(since, brief.run_at or since) > timedelta(seconds=DEFER_MAX_S):
        return await _fail(session, brief, call, reasons[0], f"not dialled: {', '.join(reasons)}", now=now)
    brief.status = next_brief_status(brief.status, BriefEvent.DEFER)
    brief.next_attempt_at, brief.deferred_since, brief.failing_since = until, since, None
    logger.info("brief %s deferred to %s: %s", brief.id, until.isoformat(), ", ".join(reasons))
    return Claim("deferred", brief.id, reasons=reasons, retry_at=until)


async def _fail(
    session: AsyncSession,
    brief: CallBrief,
    call: Call | None,
    reason: str,
    detail: str,
    *,
    now: datetime,
    ended_reason: str | None = None,
) -> Claim:
    """End the brief without dialling, and the call if it has one already."""
    await settle.fail(session, brief, str(reason), now=now)
    if call is not None:
        await lifecycle.finalise(
            session,
            call.id,
            source=FinalSource.RECONCILED,
            status=CallStatus.FAILED,
            ended_reason=ended_reason or {"MISSED": "expired"}.get(reason, str(reason).lower()),
            error=detail,
            now=now,
        )
    return Claim("failed", brief.id, call.id if call else None, reasons=(str(reason),))


async def _blocked(
    session: AsyncSession,
    brief: CallBrief,
    call: Call,
    attempt: BriefAttempt,
    decision: Decision,
    clock: Clock,
) -> Claim:
    reasons = tuple(str(reason) for reason in decision.reasons) or (decision.verdict,)
    await settle.fail(session, brief, reasons[0], now=clock.now(), event=BriefEvent.BLOCK)
    await abandon(session, call, attempt, lifecycle.BLOCKED, clock=clock)
    call.error = f"blocked by the compliance gate: {', '.join(reasons)}"
    return Claim("failed", brief.id, call.id, reasons=reasons)


# --------------------------------------------------------------------------- #
#  Dial
# --------------------------------------------------------------------------- #


async def _dial(claim: Claim, *, owner: str, clock: Clock) -> None:
    """Place a claimed call. Returns when it was answered or the attempt is over.

    Nothing raises for a call that failed: its row says why.
    """
    permit, plan = claim.permit, claim.plan
    if permit is None or plan is None:
        return
    journal = DatabaseJournal(
        workspace_id=plan.workspace_id,
        call_id=plan.call_id,
        attempt_id=plan.attempt_id or "",
        owner=owner,
        clock=clock,
    )
    try:
        await place_call(permit, plan, journal, clock=clock)
    except DialUnresolved as exc:
        logger.error("%s; waiting for the worker's report", exc)
    except (TelephonyError, PermitInvalid) as exc:
        logger.warning("call %s was not dialled: %s", plan.call_id, exc)
        # No-op when the backend has done it already.
        await journal.mark_abandoned(str(exc))


async def dial_call(call_id: str, *, owner: str = OWNER, clock: Clock = system_clock) -> None:
    """Dial one queued call of the current workspace, if it still should be."""
    async with session_scope() as session:
        call = await get_scoped(session, Call, call_id)
    if call is not None and call.brief_id and call.attempt_id is None:
        claim = await claim_brief(call.brief_id, owner=owner, clock=clock)
        await _dial(claim, owner=owner, clock=clock)


_background: set[asyncio.Task[None]] = set()


async def fire_now(brief_id: str, *, clock: Clock = system_clock) -> Claim:
    """Dial a scheduled brief now: call-now, call-me, run-now (§5.2).

    For a route: commit the brief first. Answers once it is decided, not when
    the phone is picked up; the dial goes on in this process. ``deferred`` and
    ``full`` leave the brief on its schedule. Raises ``NotFound``.
    """
    async with session_scope() as session:
        if await get_scoped(session, CallBrief, brief_id) is None:
            raise NotFound(f"brief {brief_id} not found")
    claim = await claim_brief(brief_id, due_only=False, clock=clock)
    if claim.status == "dialing":
        _start(claim, _background, owner=OWNER, clock=clock)
    return claim


async def fire_verification(phone_id: str, *, user_id: str, clock: Clock = system_clock) -> Claim:
    """Call a user's unverified phone now and speak a new code (§11.1 P1).

    For a route: hold no lock. Answers once it is decided. Refused for whatever
    reason, it leaves no call behind, and an earlier code stays good. ``skipped``:
    the phone needs no call.
    """
    code = verification.new_code()
    code_hash = await asyncio.to_thread(verification.hash_code, code)
    async with session_scope() as session:
        claim = await _claim_verification(session, phone_id, user_id, code, code_hash, clock)
    if claim.status == "dialing":
        _start(claim, _background, owner=OWNER, clock=clock)
    return claim


async def _claim_verification(
    session: AsyncSession, phone_id: str, user_id: str, code: str, code_hash: str, clock: Clock
) -> Claim:
    skipped = Claim("skipped", "")
    number = (
        await session.execute(
            select(UserPhone.e164).where(UserPhone.id == phone_id, UserPhone.user_id == user_id)
        )
    ).scalar_one_or_none()
    if number is None:
        return skipped
    await lock_for_dial(session, workspace_id=require_tenant_scope().workspace_id, phone=number)
    phone = await get_scoped(session, UserPhone, phone_id, for_update=True)
    if phone is None or phone.verified_at is not None or phone.pending_claim_until is not None:
        return skipped
    if not (await free_lines(session)).free(personal=False):
        return Claim("full", "", reasons=(str(ReasonCode.CONCURRENCY),))

    now = clock.now()
    call, attempt = await verification.begin(session, phone)
    attempt.lease_owner, attempt.lease_until = OWNER, now + timedelta(seconds=LEASE_S)
    await session.flush()
    decision = await can_dial(
        session,
        DialRequest(
            call_id=call.id, attempt_id=attempt.id, phone=phone.e164, caller_id_number_id=None,
            requested_purpose="verification", self_demo=False, workspace_id=call.workspace_id, user_id=user_id,
            agent_id=None, brief_id=None, contact_id=None, actor=f"user:{user_id}", is_admin_actor=False,
            # Whose phone it is, is what we are asking: the country's hours apply.
            recipient_tz=None, disclose_ai=True, window=None, now=now, max_duration_s=verification.MAX_CALL_S,
        ),
    )
    if not decision.allowed or decision.permit is None:
        call.attempt_id = None
        await session.flush()
        await session.delete(attempt)
        await session.flush()
        await session.delete(call)
        reasons = tuple(str(reason) for reason in decision.reasons) or (decision.verdict,)
        return Claim("failed", "", reasons=reasons, retry_at=decision.retry_at)

    plan = await verification.plan_for(session, phone, call, code)
    _apply(decision, plan)
    await verification.expect_code(session, phone, code_hash, now=now)
    call.call_metadata = {**call.call_metadata, "plan": plan.model_dump(mode="json")}
    plan.call_token, call.call_token_hash = mint_call_token()
    call.status, call.started_at, call.principal = CallStatus.DIALING, now, plan.principal
    call.room_name = build_room_name(call.id)
    attempt.audit_id, attempt.permit_nonce = decision.audit_id, decision.permit.nonce
    return Claim("dialing", "", call.id, permit=decision.permit, plan=plan)


def _start(claim: Claim, tasks: set[asyncio.Task[None]], *, owner: str, clock: Clock) -> None:
    async def run() -> None:
        try:
            await _dial(claim, owner=owner, clock=clock)
        except Exception:  # noqa: BLE001 - the reconciler settles it
            logger.exception("call %s: the dialer failed", claim.call_id)

    task = asyncio.create_task(run(), name=f"dial-{claim.call_id}")
    tasks.add(task)
    task.add_done_callback(tasks.discard)


async def finish_dials(
    tasks: set[asyncio.Task[None]] | None = None, *, timeout: float = SHUTDOWN_S
) -> None:
    """Let ringing phones finish, then give up on the rest. The journal says how
    far they got."""
    tasks = _background if tasks is None else tasks
    if tasks:
        _, late = await asyncio.wait(set(tasks), timeout=timeout)
        for task in late:
            task.cancel()
        await asyncio.gather(*late, return_exceptions=True)


class Dialer:
    """The loop that dials due briefs. Several may run at once, in any process."""

    def __init__(self, *, owner: str = OWNER, clock: Clock = system_clock) -> None:
        self.owner = owner
        self.clock = clock
        #: Set to look at once; :func:`listen` does when a brief becomes due.
        self.wake = asyncio.Event()
        self._dials: set[asyncio.Task[None]] = set()

    async def run(
        self, stop: asyncio.Event, *, alive=lambda: None, shutdown_s: float = SHUTDOWN_S
    ) -> None:
        listening = asyncio.create_task(listen(BRIEF_DUE, self.wake), name="brief-due")
        while not stop.is_set():
            self.wake.clear()
            progress = False
            try:
                progress = await self.dial_due(stop)
                alive()
            except Exception:  # noqa: BLE001 - the database may be away for a while
                logger.exception("could not look for due briefs")
            if not progress:
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), POLL_S)
        listening.cancel()
        await asyncio.gather(listening, return_exceptions=True)
        await finish_dials(self._dials, timeout=shutdown_s)

    async def drain(self) -> None:
        """Dial everything that is due and wait for it. For tests and scripts."""
        while await self.dial_due():
            await asyncio.gather(*self._dials)

    async def dial_due(self, stop: asyncio.Event | None = None) -> bool:
        """One pass. True if anything was decided, so another may find more."""
        async with session_scope() as session:
            lines = await free_lines(session)
        if not lines.free(personal=True):
            return False
        progress, full = False, not lines.free(personal=False)
        for brief in await due_briefs(now=self.clock.now(), personal_only=full):
            if stop is not None and stop.is_set():
                break
            if full and not brief.personal:
                continue
            status = await self._one(brief)
            if status == "full":
                if brief.personal:
                    break
                full = True
            progress |= status not in ("full", "skipped")
        return progress

    async def _one(self, brief: DueBrief) -> ClaimStatus:
        with with_scope(brief.workspace_id):
            try:
                claim = await claim_brief(brief.id, owner=self.owner, clock=self.clock)
            except Exception:  # noqa: BLE001 - one bad brief must not hold up the others
                logger.exception("brief %s could not be claimed", brief.id)
                await self._put_off(brief)
                return "skipped"
            if claim.status == "dialing":
                _start(claim, self._dials, owner=self.owner, clock=self.clock)
            return claim.status

    async def _put_off(self, brief: DueBrief) -> None:
        with contextlib.suppress(Exception):
            async with session_scope() as session:
                row = await get_scoped(session, CallBrief, brief.id, for_update=True)
                if row is None or row.status != BriefStatus.SCHEDULED or row.next_attempt_at is None:
                    return
                now = self.clock.now()
                if row.kind in PERSONAL_KINDS:  # its moment passes all the same
                    row.deferred_since = row.deferred_since or row.next_attempt_at
                row.failing_since = row.failing_since or now
                if now - row.failing_since > timedelta(seconds=GRACE_S):
                    await settle.fail(session, row, "INTERNAL_ERROR", now=now)
                else:
                    row.next_attempt_at = now + timedelta(seconds=ERROR_DELAY_S)


__all__ = ["Claim", "Dialer", "claim_brief", "dial_call", "finish_dials", "fire_now", "fire_verification"]
