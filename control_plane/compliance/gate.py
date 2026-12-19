"""The compliance gate: ``can_dial`` / ``can_transfer`` (ARCHITECTURE §6). Signatures frozen in W0-1.

One choke point (A7): every PSTN dial asks :func:`can_dial`, which returns a
:class:`Decision` and, on ``allow``, a :class:`~control_plane.compliance.permit.DialPermit`
bound to the attempt. Every decision is written to ``compliance_audit``.

**It fails closed.** A check that raises, a row that is missing and a setting
that makes no sense all end in a refusal (``GATE_ERROR``), never in a permit.

**Limits hold under concurrency.** The global, workspace and phone locks are
taken first, in that order, and kept until the caller's transaction ends. What is
allowed is booked in the ledger in that same transaction, so the next decision
counts it. The caller must commit the attempt together with the decision.

Checks 1 to 6 stop at the first refusal: somebody who may not call strangers at
all learns nothing about a stranger's number. The rest all run, and a refusal for
good outranks one that only says "later".
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta, timezone
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.compliance import costguard
from control_plane.compliance.audit import record_decision
from control_plane.compliance.permit import DialPermit, issue_permit
from control_plane.compliance.signals import notify
from control_plane.db.models import (
    Agent,
    BriefAttempt,
    Call,
    ComplianceAudit,
    ConsentRecord,
    Contact,
    DncEntry,
    DndRegistry,
    PhoneNumber,
    PlatformDnc,
    User,
    UserPhone,
    Workspace,
)
from control_plane.events.types import EventType
from control_plane.metering import pools
from control_plane.metering.ledger import LEDGER_TZ
from control_plane.services.credentials import agent_readiness
from control_plane.security import ratelimit
from control_plane.tenancy.platform import platform_read
from control_plane.tenancy.queries import get_scoped
from control_plane.tenancy.scope import require_tenant_scope
from core.briefs.contract import (
    PERSONAL_KINDS,
    AttemptKind,
    AttemptState,
    BriefKind,
    Purpose,
    derive_purpose,
)
from core.config.enums import CallDirection, StrEnum, TrustLevel, UsagePool, UsageSourceKind
from core.config.settings import Settings, get_settings

logger = logging.getLogger(__name__)

#: Bumped whenever the set or order of checks changes; stored on every audit row.
GATE_VERSION = "f3-1"

Verdict = Literal["allow", "defer", "block"]
DecisionKind = Literal["dial", "transfer", "verification"]


class ReasonCode(StrEnum):
    """Every reason the gate may give (§6.2). Stable strings: stored in audit rows."""

    DIALING_PAUSED = "DIALING_PAUSED"
    WORKSPACE_SUSPENDED = "WORKSPACE_SUSPENDED"
    INVALID_NUMBER = "INVALID_NUMBER"
    COUNTRY_NOT_ALLOWED = "COUNTRY_NOT_ALLOWED"
    CALLER_ID_NOT_REGISTERED = "CALLER_ID_NOT_REGISTERED"
    NOT_APPROVED = "NOT_APPROVED"
    GLOBAL_POOL_EXHAUSTED = "GLOBAL_POOL_EXHAUSTED"
    USER_CAP_CALLS = "USER_CAP_CALLS"
    USER_CAP_MINUTES = "USER_CAP_MINUTES"
    USER_CAP_USD = "USER_CAP_USD"
    USER_CAP_TARGETS = "USER_CAP_TARGETS"
    CONCURRENCY = "CONCURRENCY"
    ON_DNC = "ON_DNC"
    DND_REGISTERED = "DND_REGISTERED"
    OUTSIDE_HOURS = "OUTSIDE_HOURS"
    FREQ_CAP_24H = "FREQ_CAP_24H"
    FREQ_CAP_7D = "FREQ_CAP_7D"
    FREQ_CAP_IN_FLIGHT = "FREQ_CAP_IN_FLIGHT"
    SELF_CAP = "SELF_CAP"
    VERIFY_CAP = "VERIFY_CAP"
    AGENT_NOT_READY = "AGENT_NOT_READY"
    DISCLOSURE_REQUIRED = "DISCLOSURE_REQUIRED"
    # Transfers (§6.6).
    TRANSFER_DESTINATION_NOT_ALLOWED = "TRANSFER_DESTINATION_NOT_ALLOWED"
    # Added in F3.
    #: ``COMPLIANCE_ALLOW_PROMOTIONAL`` is off, or no DND list was ever imported.
    PROMOTIONAL_NOT_ALLOWED = "PROMOTIONAL_NOT_ALLOWED"
    #: The gate could not decide: a check failed, or its data is missing or wrong.
    GATE_ERROR = "GATE_ERROR"


@dataclass(frozen=True)
class DialRequest:
    """Everything the gate needs to decide one dial. Built by the dialer (or the
    legacy ``launch`` adapter); never from client input directly."""

    call_id: str
    attempt_id: str | None
    phone: str
    #: ``phone_numbers.id`` used as caller ID; None means the shared DID.
    caller_id_number_id: str | None
    #: The brief's requested purpose; the gate derives the effective one (§4.2).
    requested_purpose: Purpose | None
    self_demo: bool
    workspace_id: str
    user_id: str | None
    agent_id: str | None
    brief_id: str | None
    contact_id: str | None
    #: ``user:<id>`` / ``system:<reason>`` / ``admin:<id>`` / ``api:<route>``.
    actor: str
    is_admin_actor: bool
    recipient_tz: str | None
    disclose_ai: bool
    #: Brief-level calling window, in ``recipient_tz``; the global one applies too.
    window: tuple[time, time] | None
    now: datetime
    #: Optional context for checks and audit (``survey`` is promotional, a
    #: wake-up may ring outside hours, and the spend reservation is bounded by
    #: the call's length). None on paths that have no brief.
    kind: BriefKind | None = None
    preset: str | None = None
    max_duration_s: int | None = None


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    reasons: tuple[ReasonCode, ...] = ()
    effective_purpose: Purpose | None = None
    #: True when a check was skipped because the target is exempt (e.g. self).
    exempt: bool = False
    #: For ``defer``: when to try again.
    retry_at: datetime | None = None
    audit_id: int | None = None
    #: Present only on ``allow`` dial decisions.
    permit: DialPermit | None = None
    #: Present only on ``allow`` transfer decisions: the number the label resolved to.
    destination_e164: str | None = None
    #: On ``allow``: how long the call may last. The plan must not exceed it: the
    #: budget was booked for this and no more.
    max_duration_s: int | None = None
    #: On ``allow``: the number to call from. All None means the shared DID, which
    #: a call to somebody else never gets unless an admin placed it.
    caller_id_number_id: str | None = None
    caller_id_e164: str | None = None
    outbound_trunk_id: str | None = None
    checks: tuple[dict, ...] = field(default=(), compare=False)

    @property
    def allowed(self) -> bool:
        return self.verdict == "allow"


#: Retry delays for refusals that pass by themselves.
CONCURRENCY_RETRY = timedelta(seconds=30)
IN_FLIGHT_RETRY = timedelta(minutes=2)
PAUSED_RETRY = timedelta(minutes=15)
ERROR_RETRY = timedelta(minutes=5)

#: Time zones of the countries we may call. A contact's zone is typed in by a
#: user, so it may narrow the calling hours but never widen them.
COUNTRY_TZ = {"+91": ZoneInfo("Asia/Kolkata")}

#: Transfers per call. A caller who was passed on is gone, so more is a loop.
MAX_TRANSFERS = 3
#: What a transferred call is booked at: nobody reports how long it lasted.
TRANSFER_S = 600

_E164 = re.compile(r"\+[1-9][0-9]{6,14}")
#: National numbers have ten digits. Those starting with 0 or 1 are services
#: (1800, 1860, 112), not people.
_INDIAN = re.compile(r"\+91[2-9][0-9]{9}")


@dataclass
class _Findings:
    """The checks of one decision, in order."""

    checks: list[dict[str, Any]] = field(default_factory=list)
    blocks: list[ReasonCode] = field(default_factory=list)
    defers: list[ReasonCode] = field(default_factory=list)
    retry_at: datetime | None = None
    purpose: Purpose | None = None
    max_duration_s: int | None = None
    caller_id: PhoneNumber | None = None
    pool: UsagePool | None = None

    @property
    def refused(self) -> bool:
        return bool(self.blocks or self.defers)

    def ok(self, check: str, **facts: Any) -> None:
        self.checks.append({"check": check, "result": "pass", **facts})

    def skip(self, check: str, why: str) -> None:
        self.checks.append({"check": check, "result": "exempt", "why": why})

    def block(self, check: str, code: ReasonCode, **facts: Any) -> None:
        self.checks.append({"check": check, "result": "block", "code": str(code), **facts})
        self.blocks.append(code)

    def defer(self, check: str, code: ReasonCode, retry_at: datetime, **facts: Any) -> None:
        self.checks.append(
            {"check": check, "result": "defer", "code": str(code), "retry_at": retry_at.isoformat(), **facts}
        )
        self.defers.append(code)
        self.retry_at = max(self.retry_at or retry_at, retry_at)

    def later(
        self, check: str, code: ReasonCode, retry_at: datetime, *, personal: bool, **facts: Any
    ) -> None:
        """A wake-up an hour late is no wake-up: personal calls fail, and the user is told."""
        if personal:
            self.block(check, code, **facts)
        else:
            self.defer(check, code, retry_at, **facts)

    @property
    def verdict(self) -> Verdict:
        return "block" if self.blocks else "defer" if self.defers else "allow"

    @property
    def reasons(self) -> tuple[ReasonCode, ...]:
        return tuple(dict.fromkeys((*self.blocks, *self.defers)))


# --------------------------------------------------------------------------- #
#  Dialling
# --------------------------------------------------------------------------- #


async def can_dial(session: AsyncSession, req: DialRequest) -> Decision:
    """Decide one dial and audit it.

    Contract (frozen): takes the global → ``ws:{id}`` → ``phone:{e164}``
    advisory locks, runs the checks of §6.2 in order, writes one
    ``compliance_audit`` row in ``session``'s transaction, and on ``allow``
    returns a permit bound to ``(attempt_id, call_id, phone)``.

    Needs the tenant scope of ``req.workspace_id``. A database that does not
    answer raises: there is no decision then, and no permit.
    """
    if require_tenant_scope().workspace_id != req.workspace_id:
        raise ValueError("can_dial() must run in the scope of the workspace that calls")
    await session.flush()
    await pools.lock_spending(session, req.workspace_id)
    await pools.advisory_lock(session, f"phone:{req.phone}")

    found = await _checked(session, req)
    permit = None
    if found.verdict == "allow":
        await pools.reserve_call(
            session,
            workspace_id=req.workspace_id,
            pool=found.pool,
            at=req.now,
            source_kind=UsageSourceKind.CALL,
            source_id=req.call_id,
            seconds=found.max_duration_s,
        )
        permit = issue_permit(attempt_id=req.attempt_id, call_id=req.call_id, phone=req.phone, now=req.now)
    audit_id = await record_decision(
        session,
        workspace_id=req.workspace_id,
        kind="verification" if found.purpose == "verification" else "dial",
        verdict=found.verdict,
        phone=req.phone[:32],
        purpose=found.purpose,
        reasons=found.reasons,
        exempt=found.purpose == "personal_self",
        checks=found.checks,
        actor=req.actor[:80],
        brief_id=req.brief_id,
        attempt_id=req.attempt_id,
        call_id=req.call_id,
        gate_version=GATE_VERSION,
        occurred_at=req.now,
    )
    if found.refused:
        logger.info("call %s: %s by the gate: %s", req.call_id, found.verdict, ", ".join(found.reasons))
        reasons = [str(reason) for reason in found.reasons]
        if found.blocks:
            await notify(
                session, EventType.COMPLIANCE_BLOCKED, subject_type="call", subject_id=req.call_id,
                payload={"brief_id": req.brief_id, "reasons": reasons},
            )
        # The user is told once a day: a campaign is refused once per number.
        if any(reason.startswith("USER_CAP_") for reason in reasons) and await ratelimit.hit(
            session, f"cap_notice:{req.workspace_id}", limit=1, window_s=ratelimit.DAY_S, now=req.now
        ):
            await notify(
                session, EventType.USAGE_CAP_REACHED, subject_type="call", subject_id=req.call_id,
                payload={"reasons": reasons},
            )
    return _decision(found, audit_id=audit_id, permit=permit)


async def preview_dial(session: AsyncSession, req: DialRequest) -> Decision:
    """What :func:`can_dial` would say now. No permit, nothing booked, no audit row.

    Without ``agent_id`` the agent is not checked.
    """
    if require_tenant_scope().workspace_id != req.workspace_id:
        raise ValueError("preview_dial() must run in the scope of the workspace that asks")
    return _decision(await _checked(session, req, preview=True), audit_id=None, permit=None)


def _decision(found: _Findings, *, audit_id: int | None, permit: DialPermit | None) -> Decision:
    allowed = found.verdict == "allow"
    caller_id = found.caller_id if allowed else None
    return Decision(
        verdict=found.verdict,
        reasons=found.reasons,
        effective_purpose=found.purpose,
        exempt=found.purpose == "personal_self",
        retry_at=found.retry_at if found.verdict == "defer" else None,
        audit_id=audit_id,
        permit=permit,
        max_duration_s=found.max_duration_s if allowed else None,
        caller_id_number_id=caller_id.id if caller_id else None,
        caller_id_e164=caller_id.e164 if caller_id else None,
        outbound_trunk_id=caller_id.outbound_trunk_id if caller_id else None,
        checks=tuple(found.checks),
    )


async def _checked(session: AsyncSession, req: DialRequest, *, preview: bool = False) -> _Findings:
    """Run the checks. Whatever goes wrong in them is a refusal."""
    found = _Findings()
    try:
        # A savepoint: the audit row must still be writable after a failed statement.
        async with session.begin_nested():
            await _run_checks(session, req, found, preview=preview)
            if not found.refused and (found.pool is None or not found.max_duration_s or found.purpose is None):
                raise RuntimeError("the checks ended without a decision")
    except Exception as exc:  # noqa: BLE001
        logger.exception("call %s: the compliance gate could not decide", req.call_id)
        found.later(
            "gate", ReasonCode.GATE_ERROR, req.now + ERROR_RETRY, personal=_is_personal(req),
            error=type(exc).__name__,
        )
    return found


def _is_personal(req: DialRequest) -> bool:
    """Calls somebody is waiting for at this minute."""
    return req.kind in PERSONAL_KINDS or req.requested_purpose == "verification"


async def _run_checks(session: AsyncSession, req: DialRequest, found: _Findings, *, preview: bool) -> None:
    settings, now, personal = get_settings(), req.now, _is_personal(req)
    if now.tzinfo is None:
        raise ValueError("`now` must be an aware datetime")
    if not preview:
        await _check_request(session, req)

    # 1. Only a real dial may trip the breaker.
    if await costguard.dialing_paused(session) or (
        not preview and await costguard.check_spike(session, now)
    ):
        found.later("dialing", ReasonCode.DIALING_PAUSED, now + PAUSED_RETRY, personal=personal)
        return
    found.ok("dialing")

    # 2
    workspace = await _active_workspace(session, req.workspace_id)
    if workspace is None:
        found.block("workspace", ReasonCode.WORKSPACE_SUSPENDED)
        return
    found.ok("workspace", trust=workspace.trust_level)

    # 3
    if problem := _number_problem(req.phone, settings):
        found.block("number", problem)
        return
    found.ok("number")

    # 4
    purpose = await _effective_purpose(session, req, workspace)
    to_self = purpose == "personal_self"
    found.purpose = purpose
    found.ok("purpose", purpose=purpose, requested=req.requested_purpose)

    # 6 before 5: in the sandbox, approval is what is missing, not a number.
    if not to_self and purpose != "verification" and workspace.trust_level != TrustLevel.APPROVED:
        found.block("trust", ReasonCode.NOT_APPROVED)
        return
    found.ok("trust")

    # 5
    may_share = to_self or purpose == "verification" or req.is_admin_actor
    if not await _find_caller_id(session, req, found, settings, may_share=may_share):
        return

    # 7, 8
    found.pool = (
        UsagePool.SELF if to_self else UsagePool.PLATFORM if purpose == "verification" else UsagePool.APPROVED
    )
    await _check_budget(
        session, found, workspace_id=req.workspace_id, leave_out=req.call_id,
        wanted_s=min(req.max_duration_s or settings.max_call_seconds, settings.max_call_seconds),
        now=now, personal=personal,
    )
    # 9
    await _check_concurrency(session, req, found, settings, to_self=to_self)
    # 10, 11
    await _check_dnc(session, found, req.phone, to_self=to_self)
    await _check_dnd(session, found, req.phone, purpose, settings)
    # 12
    hours: list[Hours] = []
    if to_self:
        found.skip("hours", "own phone")
    else:
        hours = _hours(req.phone, req.recipient_tz, settings)
    if req.window is not None:
        # The brief's own hours bind every call, the user's own included.
        tz = ZoneInfo(req.recipient_tz) if req.recipient_tz else _country_tz(req.phone)
        hours.append((tz, req.window))
    if hours:
        _check_hours(found, hours, now)
    # 13, 14
    await _check_frequency(session, req, found, purpose, settings)
    # 15
    if purpose == "verification":
        found.skip("agent", "scripted call")
    elif preview and req.agent_id is None:
        found.skip("agent", "not asked")
    elif await _agent_ready(session, req.agent_id):
        found.ok("agent")
    else:
        found.block("agent", ReasonCode.AGENT_NOT_READY)
    # 16
    if to_self:
        found.skip("disclosure", "own phone")
    elif req.disclose_ai:
        found.ok("disclosure")
    else:
        found.block("disclosure", ReasonCode.DISCLOSURE_REQUIRED)


async def _check_request(session: AsyncSession, req: DialRequest) -> None:
    """What the request says must match the rows that exist already."""
    if not req.attempt_id:
        raise ValueError("a permit is for one attempt, and the request names none")
    attempt = await get_scoped(session, BriefAttempt, req.attempt_id)
    if attempt is not None and (
        attempt.state != AttemptState.CLAIMED
        or attempt.permit_nonce is not None
        or attempt.call_id not in (None, req.call_id)
        or attempt.brief_id != req.brief_id
        or (attempt.kind == AttemptKind.VERIFICATION) != (req.requested_purpose == "verification")
    ):
        raise ValueError("the attempt was decided already, or is for something else")
    call = await get_scoped(session, Call, req.call_id)
    if call is not None and call.phone_number != req.phone:
        raise ValueError("the call is to another number")


async def _agent_ready(session: AsyncSession, agent_id: str | None) -> bool:
    agent = await get_scoped(session, Agent, agent_id) if agent_id else None
    if agent is None or not agent.is_active:
        return False
    return bool((await agent_readiness(session, agent.config or {}))["ready"])


async def _active_workspace(session: AsyncSession, workspace_id: str) -> Workspace | None:
    """The workspace, unless it or its owner is suspended."""
    workspace = (
        await session.execute(select(Workspace).where(Workspace.id == workspace_id))
    ).scalar_one_or_none()
    if (
        workspace is None
        or not workspace.is_active
        or workspace.trust_level not in (TrustLevel.SANDBOX, TrustLevel.APPROVED)
    ):
        return None
    if workspace.owner_user_id:
        with platform_read():
            active = (
                await session.execute(select(User.is_active).where(User.id == workspace.owner_user_id))
            ).scalar_one_or_none()
        if not active:
            return None
    return workspace


def _number_problem(phone: str, settings: Settings) -> ReasonCode | None:
    if not _E164.fullmatch(phone):
        return ReasonCode.INVALID_NUMBER
    if not phone.startswith(tuple(settings.allowed_dial_prefix_list)):
        return ReasonCode.COUNTRY_NOT_ALLOWED
    if phone.startswith("+91") and not _INDIAN.fullmatch(phone):
        return ReasonCode.INVALID_NUMBER
    return None


async def own_phones(session: AsyncSession, workspace: Workspace, now: datetime) -> list[UserPhone]:
    """The owner's verified phones that are not in a takeover's cooling-off, primary first."""
    if not workspace.owner_user_id:
        return []
    rows = await session.execute(
        select(UserPhone)
        .where(
            UserPhone.user_id == workspace.owner_user_id,
            UserPhone.verified_at.is_not(None),
            or_(UserPhone.pending_claim_until.is_(None), UserPhone.pending_claim_until <= now),
        )
        .order_by(UserPhone.is_primary.desc(), UserPhone.verified_at)
    )
    return list(rows.scalars())


async def _effective_purpose(session: AsyncSession, req: DialRequest, workspace: Workspace) -> Purpose:
    """§4.2, from our own rows. The request's own word only counts for a verification."""
    if req.requested_purpose == "verification":
        if req.brief_id is not None or req.kind is not None:
            raise ValueError("a brief cannot ask for a verification call")
        asked_for = await session.execute(
            select(UserPhone.id).where(
                UserPhone.e164 == req.phone, UserPhone.user_id == workspace.owner_user_id
            )
        )
        if asked_for.first() is None:
            raise ValueError("nobody here asked to verify this number")
        return "verification"
    own = req.user_id in (None, workspace.owner_user_id) and any(
        phone.e164 == req.phone for phone in await own_phones(session, workspace, req.now)
    )
    purpose = derive_purpose(
        req.kind or "scheduled_intent", preset=req.preset, target_is_own_verified_phone=own
    )
    if purpose == "service" and req.requested_purpose == "promotional":
        return "promotional"  # a request may only make it stricter
    return purpose


async def _find_caller_id(
    session: AsyncSession, req: DialRequest, found: _Findings, settings: Settings, *, may_share: bool
) -> bool:
    """Check 5. True when there is a number this call may come from."""
    if req.caller_id_number_id is None and may_share:
        if not settings.shared_did:
            found.block("caller_id", ReasonCode.CALLER_ID_NOT_REGISTERED, why="SHARED_DID is not set")
            return False
        found.ok("caller_id", shared=True)
        return True
    stmt = select(PhoneNumber).where(
        PhoneNumber.is_active,
        PhoneNumber.is_shared.is_(False),
        PhoneNumber.registered_at.is_not(None),
        PhoneNumber.registered_at <= req.now,
        func.coalesce(PhoneNumber.outbound_trunk_id, "") != "",
        PhoneNumber.e164 != (settings.shared_did or ""),
    )
    if req.caller_id_number_id is not None:
        stmt = stmt.where(PhoneNumber.id == req.caller_id_number_id)
    stmt = stmt.order_by(PhoneNumber.outbound_caller_id.desc(), PhoneNumber.created_at, PhoneNumber.id)
    number = (await session.execute(stmt.limit(1))).scalar_one_or_none()
    if number is None:
        found.block("caller_id", ReasonCode.CALLER_ID_NOT_REGISTERED)
        return False
    found.caller_id = number
    found.ok("caller_id", number_id=number.id)
    return True


async def _check_budget(
    session: AsyncSession, found: _Findings, *, workspace_id: str, leave_out: str | None, wanted_s: int,
    now: datetime, personal: bool,
) -> None:
    """Checks 7 and 8. A call gets what is left of the day, if that is worth a call."""
    left = await pools.remaining(
        session, workspace_id=workspace_id, pool=found.pool, at=now, leave_out=leave_out
    )
    tomorrow, shortest = _next_day(now), min(wanted_s, costguard.MIN_CALL_S)
    out_of_pool = left.global_calls < 1 or pools.affordable_seconds(left.pool_usd) < shortest
    if out_of_pool:
        found.later("global_pool", ReasonCode.GLOBAL_POOL_EXHAUSTED, tomorrow, personal=personal)
    else:
        found.ok("global_pool", pool=str(found.pool))
    short = [
        code
        for code, is_short in (
            (ReasonCode.USER_CAP_CALLS, left.calls < 1),
            (ReasonCode.USER_CAP_MINUTES, left.seconds < shortest),
            (ReasonCode.USER_CAP_USD, pools.affordable_seconds(left.usd) < shortest),
        )
        if is_short
    ]
    for code in short:
        found.later("workspace_caps", code, tomorrow, personal=personal)
    if short or out_of_pool:
        return
    found.max_duration_s = int(
        min(wanted_s, left.seconds, pools.affordable_seconds(min(left.usd, left.pool_usd)))
    )
    found.ok("workspace_caps", max_duration_s=found.max_duration_s)


def _next_day(now: datetime) -> datetime:
    """When the ledger starts a new day."""
    tomorrow = now.astimezone(LEDGER_TZ).date() + timedelta(days=1)
    return datetime.combine(tomorrow, time(), LEDGER_TZ).astimezone(timezone.utc)


async def _check_concurrency(
    session: AsyncSession, req: DialRequest, found: _Findings, settings: Settings, *, to_self: bool
) -> None:
    lines = await costguard.lines_in_use(session, workspace_id=req.workspace_id, call_id=req.call_id)
    ceiling = settings.max_concurrent_calls
    for_others = ceiling * (100 - settings.personal_reserve_pct) / 100
    if to_self:
        mine, allowed = lines.workspace_self, 1.0
    else:
        mine = lines.workspace_others
        allowed = (await pools.workspace_caps(session, req.workspace_id, found.pool)).concurrent
    full = lines.total >= ceiling or (not to_self and lines.others >= for_others)
    if full or mine >= allowed:
        found.defer(
            "concurrency", ReasonCode.CONCURRENCY, req.now + CONCURRENCY_RETRY,
            scope="platform" if full else "workspace",
        )
    else:
        found.ok("concurrency")


async def _check_dnc(session: AsyncSession, found: _Findings, phone: str, *, to_self: bool) -> None:
    with platform_read():
        listed = (
            await session.execute(
                select(PlatformDnc.phone).where(PlatformDnc.phone == phone, PlatformDnc.cleared_at.is_(None))
            )
        ).first()
    if listed is not None:
        found.block("dnc", ReasonCode.ON_DNC, list="platform")
        return
    if to_self:
        # The user's own list does not stop their own wake-up.
        found.ok("dnc", lists="platform only")
        return
    entry = (await session.execute(select(DncEntry.id).where(DncEntry.phone == phone))).first()
    contact = (
        await session.execute(
            select(Contact.id).where(Contact.phone_number == phone, Contact.do_not_call.is_(True))
        )
    ).first()
    if entry is not None or contact is not None:
        found.block("dnc", ReasonCode.ON_DNC, list="workspace" if entry else "contact")
    else:
        found.ok("dnc")


async def _check_dnd(
    session: AsyncSession, found: _Findings, phone: str, purpose: Purpose, settings: Settings
) -> None:
    if purpose in ("personal_self", "verification"):
        found.skip("dnd", "not a business call")
        return
    listed = (
        await session.execute(select(DndRegistry.phone).where(DndRegistry.phone == phone))
    ).first() is not None
    if purpose == "promotional":
        has_list = (await session.execute(select(DndRegistry.phone).limit(1))).first() is not None
        if not settings.compliance_allow_promotional or not has_list:
            found.block(
                "promotional", ReasonCode.PROMOTIONAL_NOT_ALLOWED,
                why="no DND list imported" if settings.compliance_allow_promotional else "switched off",
            )
        if listed:
            found.block("dnd", ReasonCode.DND_REGISTERED)
        elif has_list:
            found.ok("dnd")
        return
    if listed and not await _knows_the_caller(session, phone):
        found.block("dnd", ReasonCode.DND_REGISTERED)
    else:
        found.ok("dnd", listed=listed)


async def _knows_the_caller(session: AsyncSession, phone: str) -> bool:
    """They agreed to calls from this workspace, or called it themselves."""
    consent = (
        await session.execute(
            select(ConsentRecord.status)
            .where(ConsentRecord.phone == phone, ConsentRecord.kind == "marketing")
            .order_by(ConsentRecord.recorded_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if consent is not None:
        return consent == "granted"
    called = await session.execute(
        select(Call.id).where(Call.phone_number == phone, Call.direction == CallDirection.INBOUND).limit(1)
    )
    return called.first() is not None


# -- hours ------------------------------------------------------------------ #

Window = tuple[time, time]
Hours = tuple[ZoneInfo, Window]


def _country_tz(phone: str) -> ZoneInfo:
    for prefix, tz in COUNTRY_TZ.items():
        if phone.startswith(prefix):
            return tz
    raise ValueError(f"no time zone is known for {phone[:4]}...")


def parse_window(text: str) -> Window:
    """``HH:MM-HH:MM``. ``21:00-02:00`` wraps past midnight."""
    start, _, end = text.partition("-")
    window = time.fromisoformat(start.strip()), time.fromisoformat(end.strip())
    if window[0] == window[1]:
        raise ValueError(f"an empty calling window: {text!r}")
    return window


def _hours(phone: str, recipient_tz: str | None, settings: Settings) -> list[Hours]:
    zones = [_country_tz(phone)]
    if recipient_tz and recipient_tz != zones[0].key:
        zones.append(ZoneInfo(recipient_tz))
    window = parse_window(settings.calling_window)
    return [(tz, window) for tz in zones]


def _open(hours: Iterable[Hours], at: datetime) -> bool:
    for tz, (start, end) in hours:
        local = at.astimezone(tz).time()
        inside = start <= local < end if start < end else local >= start or local < end
        if not inside:
            return False
    return True


def _check_hours(found: _Findings, hours: list[Hours], now: datetime) -> None:
    if _open(hours, now):
        found.ok("hours")
        return
    openings = [
        datetime.combine(now.astimezone(tz).date() + timedelta(days=day), start, tz).astimezone(timezone.utc)
        for tz, (start, _) in hours
        for day in range(4)
    ]
    # Windows that never overlap: look again tomorrow, the request may change.
    retry_at = min((at for at in openings if at > now and _open(hours, at)), default=now + timedelta(days=1))
    found.defer("hours", ReasonCode.OUTSIDE_HOURS, retry_at)


# -- frequency -------------------------------------------------------------- #


async def _check_frequency(
    session: AsyncSession, req: DialRequest, found: _Findings, purpose: Purpose, settings: Settings
) -> None:
    """Checks 13 and 14. An attempt counts from the moment the phone may have rung."""
    now, tomorrow = req.now, _next_day(req.now)
    today = or_(
        BriefAttempt.sip_requested_at >= tomorrow - timedelta(days=1),
        BriefAttempt.state.in_(costguard.LIVE_ATTEMPTS),
    )
    to_phone = Call.phone_number == req.phone

    def attempts(*where: Any):
        return (
            select(BriefAttempt.sip_requested_at)
            .join(Call, Call.id == BriefAttempt.call_id)
            .where(Call.id != req.call_id, *where)
        )

    async def count(*where: Any) -> int:
        with platform_read():
            return len((await session.execute(attempts(*where))).all())

    if purpose == "personal_self":
        made = await count(to_phone, today, BriefAttempt.effective_purpose == "personal_self")
        if made >= settings.self_phone_daily_calls:
            found.later("frequency", ReasonCode.SELF_CAP, tomorrow, personal=_is_personal(req))
        else:
            found.ok("frequency")
        return

    with platform_read():
        busy = (
            await session.execute(
                select(Call.id)
                .outerjoin(BriefAttempt, BriefAttempt.id == Call.attempt_id)
                .where(to_phone, Call.id != req.call_id, costguard.is_live())
                .limit(1)
            )
        ).first() is not None
    if busy:
        found.defer("frequency", ReasonCode.FREQ_CAP_IN_FLIGHT, now + IN_FLIGHT_RETRY)

    if purpose == "verification":
        is_check = BriefAttempt.kind == AttemptKind.VERIFICATION
        if (
            await count(to_phone, today, is_check) >= settings.verify_per_target_daily
            or await count(Call.workspace_id == req.workspace_id, today, is_check)
            >= settings.verify_per_ws_daily
        ):
            found.block("frequency", ReasonCode.VERIFY_CAP)
        elif not busy:
            found.ok("frequency")
        return

    # A user's calls to their own phone say nothing about how often others ring it.
    not_self = BriefAttempt.effective_purpose.is_distinct_from("personal_self")
    for code, most, span in (
        (ReasonCode.FREQ_CAP_24H, settings.freq_cap_24h, timedelta(hours=24)),
        (ReasonCode.FREQ_CAP_7D, settings.freq_cap_7d, timedelta(days=7)),
    ):
        if most < 1:
            found.defer("frequency", code, now + span, limit=most)
            continue
        newest_first = (
            attempts(to_phone, not_self, BriefAttempt.sip_requested_at > now - span)
            .order_by(BriefAttempt.sip_requested_at.desc())
            .limit(most)
        )
        with platform_read():
            recent = (await session.execute(newest_first)).scalars().all()
        if len(recent) >= most:
            found.defer("frequency", code, recent[-1] + span, limit=most)
        elif not busy:
            found.ok("frequency", days=span.days)

    spoken_to = (
        await session.execute(
            select(Call.phone_number)
            .distinct()
            .join(BriefAttempt, BriefAttempt.call_id == Call.id)
            .where(Call.id != req.call_id, not_self, today)
        )
    ).scalars().all()
    if req.phone not in spoken_to and len(spoken_to) >= settings.ws_daily_unique_targets:
        found.defer("targets", ReasonCode.USER_CAP_TARGETS, tomorrow)
    else:
        found.ok("targets")


# --------------------------------------------------------------------------- #
#  Transfers
# --------------------------------------------------------------------------- #


async def can_transfer(
    session: AsyncSession, call: Call, destination: str, *, now: datetime
) -> Decision:
    """Decide a live transfer (§6.6). Frozen signature.

    ``destination`` is a *label* (``owner``, ``helpline``, ``front_desk``)
    mapped here to a number, never a raw number from the LLM. Allowed:
    the user's own verified phones and ``HELPLINE_NUMBER`` always; anything else
    only for approved workspaces with a registered DID, through the gate with
    purpose ``service``, including calling hours, which is what ``now`` is
    for. An ``allow`` carries the resolved number in ``destination_e164``; every
    other verdict leaves it None, so the caller cannot dial a refused one. Writes
    a ``compliance_audit`` row of kind ``transfer``.
    """
    if require_tenant_scope().workspace_id != call.workspace_id:
        raise ValueError("can_transfer() must run in the scope of the call's workspace")
    call_id, agent_id, workspace_id = call.id, call.agent_id, call.workspace_id
    await session.flush()
    await pools.lock_spending(session, workspace_id)

    found = _Findings()
    number: str | None = None
    try:
        async with session.begin_nested():
            number = await _check_transfer(session, found, workspace_id, call_id, agent_id, destination, now)
            if not found.refused and not number:
                raise RuntimeError("the checks ended without a number")
    except Exception as exc:  # noqa: BLE001
        logger.exception("call %s: the compliance gate could not decide a transfer", call_id)
        found.block("gate", ReasonCode.GATE_ERROR, error=type(exc).__name__)

    # Nobody calls back for a transfer: "later" is a no as well.
    verdict: Verdict = "block" if found.refused else "allow"
    audit_id = await record_decision(
        session,
        workspace_id=workspace_id,
        kind="transfer",
        verdict=verdict,
        # The label when it resolved to nothing: the model may have put anything in it.
        phone=(number or f"label:{destination}")[:32],
        purpose=found.purpose,
        reasons=found.reasons,
        exempt=found.purpose == "personal_self",
        checks=found.checks,
        actor="system:transfer",
        call_id=call_id,
        gate_version=GATE_VERSION,
        occurred_at=now,
    )
    if verdict == "allow" and found.pool is not None:
        await pools.reserve_call(
            session, workspace_id=workspace_id, pool=found.pool, at=now, source_kind=UsageSourceKind.CALL,
            source_id=f"transfer:{audit_id}", seconds=TRANSFER_S,
        )
    return Decision(
        verdict=verdict,
        reasons=found.reasons,
        effective_purpose=found.purpose,
        exempt=found.purpose == "personal_self",
        audit_id=audit_id,
        destination_e164=number if verdict == "allow" else None,
        checks=tuple(found.checks),
    )


async def _check_transfer(
    session: AsyncSession, found: _Findings, workspace_id: str, call_id: str, agent_id: str | None,
    destination: str, now: datetime,
) -> str | None:
    """The number behind the label. The findings say whether it may be used."""
    settings, refused = get_settings(), ReasonCode.TRANSFER_DESTINATION_NOT_ALLOWED
    call = await get_scoped(session, Call, call_id)
    if call is None or call.ended_at is not None or call.direction == CallDirection.WEB:
        found.block("call", refused, why="no phone call in progress")
        return None
    workspace = await _active_workspace(session, workspace_id)
    if workspace is None:
        found.block("workspace", ReasonCode.WORKSPACE_SUSPENDED)
        return None
    label = (destination or "").strip().lower()

    if label == "helpline":
        found.purpose = "service"
        found.ok("destination", label=label)
        return settings.helpline_number

    if await _transfers_made(session, call_id) >= MAX_TRANSFERS:
        found.block("destination", refused, why="transferred too often")
        return None
    own = await own_phones(session, workspace, now)
    if label == "owner" and own:
        found.purpose, found.pool = "personal_self", UsagePool.SELF
        found.ok("destination", label=label)
        return own[0].e164
    agent = await get_scoped(session, Agent, agent_id) if agent_id else None
    number = re.sub(r"[\s()-]", "", str(((agent.config if agent else None) or {}).get("transfer_number") or ""))
    if label != "front_desk" or not number:
        found.block("destination", refused)
        return None
    if any(phone.e164 == number for phone in own):
        found.purpose, found.pool = "personal_self", UsagePool.SELF
        found.ok("destination", label=label, own_phone=True)
        return number

    found.purpose, found.pool = "service", UsagePool.APPROVED
    if workspace.trust_level != TrustLevel.APPROVED:
        found.block("trust", ReasonCode.NOT_APPROVED)
        return None
    if problem := _number_problem(number, settings):
        found.block("number", problem)
        return None
    if await costguard.dialing_paused(session):
        found.block("dialing", ReasonCode.DIALING_PAUSED)
        return None
    await pools.advisory_lock(session, f"phone:{number}")
    req = DialRequest(
        call_id=call_id, attempt_id=None, phone=number, caller_id_number_id=None, requested_purpose="service",
        self_demo=False, workspace_id=workspace_id, user_id=None, agent_id=agent_id, brief_id=None,
        contact_id=None, actor="system:transfer", is_admin_actor=False, recipient_tz=None, disclose_ai=True,
        window=None, now=now,
    )
    if not await _find_caller_id(session, req, found, settings, may_share=False):
        return None
    # The call itself stays booked: the transferred leg comes on top of it.
    await _check_budget(
        session, found, workspace_id=workspace_id, leave_out=None, wanted_s=TRANSFER_S, now=now, personal=False
    )
    await _check_dnc(session, found, number, to_self=False)
    await _check_dnd(session, found, number, "service", settings)
    _check_hours(found, _hours(number, None, settings), now)
    await _check_frequency(session, req, found, "service", settings)
    return number


async def _transfers_made(session: AsyncSession, call_id: str) -> int:
    rows = await session.execute(
        select(ComplianceAudit.id).where(
            ComplianceAudit.call_id == call_id,
            ComplianceAudit.kind == "transfer",
            ComplianceAudit.verdict == "allow",
        )
    )
    return len(rows.all())


__all__ = [
    "GATE_VERSION",
    "Decision",
    "DecisionKind",
    "DialRequest",
    "ReasonCode",
    "Verdict",
    "can_dial",
    "can_transfer",
    "own_phones",
    "parse_window",
    "preview_dial",
]
