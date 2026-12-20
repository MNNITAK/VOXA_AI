"""Do-not-call lists, the gate's decisions, budgets, and the worker's reports about them.

Three routers: the user's own (``/compliance``, ``/usage``), the platform admin's
switches, and what the worker may ask during a call (``/internal/v1``).
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from datetime import date, datetime, time, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import AdminScope, Scope, WorkerCall, require_call
from control_plane.compliance import costguard, disclosure, suppression
from control_plane.compliance.gate import DialRequest, can_transfer, preview_dial, transfer_failed
from control_plane.db.locks import lock_lines
from control_plane.db.models import ComplianceAudit, ConsentRecord, DncEntry, PlatformDnc, Workspace
from control_plane.db.session import get_session, session_scope
from control_plane.leads import followup
from control_plane.metering import brakes, pools
from control_plane.metering.ledger import LEDGER_TZ, ledger_day
from control_plane.security import ratelimit
from control_plane.services.telephony import TelephonyError, normalise_number
from control_plane.tenancy.queries import get_scoped, locate, require_scoped
from core.briefs.contract import BriefKind
from core.config.enums import TrustLevel, UsageCategory, UsagePool
from core.nlp import reconsent
from core.utils.clock import system_clock

logger = logging.getLogger(__name__)

router = APIRouter(tags=["compliance"])
#: Mounted under ``/admin``, in system scope.
admin_router = APIRouter(tags=["admin"])
internal_router = APIRouter(tags=["internal"])

#: Enough for a form that checks a number as it is typed; too little to look up a list.
CHECKS_PER_HOUR = 60

Limit = Annotated[int, Query(ge=1, le=200)]
Offset = Annotated[int, Query(ge=0)]


def _number(raw: str) -> str:
    try:
        return normalise_number(raw)
    except TelephonyError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


class _Row(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# --------------------------------------------------------------------------- #
#  The workspace's own list
# --------------------------------------------------------------------------- #


class DncIn(BaseModel):
    phone: str = Field(max_length=32)
    reason: str | None = Field(default=None, max_length=500)


class DncOut(_Row):
    id: str
    phone: str
    #: ``opt_out_unconfirmed``, ``opt_out_confirmed``, ``manual`` or ``import``.
    source: str
    reason: str | None
    call_id: str | None
    created_at: datetime


@router.get("/compliance/dnc", response_model=list[DncOut])
async def list_dnc(
    limit: Limit = 100, offset: Offset = 0, session: AsyncSession = Depends(get_session)
) -> list[DncEntry]:
    """Numbers this workspace does not call."""
    stmt = select(DncEntry).order_by(DncEntry.created_at.desc(), DncEntry.id).limit(limit).offset(offset)
    return list((await session.execute(stmt)).scalars())


@router.post("/compliance/dnc", response_model=DncOut, status_code=status.HTTP_201_CREATED)
async def add_dnc(payload: DncIn, scope: Scope, session: AsyncSession = Depends(get_session)) -> DncEntry:
    """Stop this workspace from calling a number. Adding it again changes nothing."""
    phone = _number(payload.phone)
    await suppression.add_dnc(
        session, workspace_id=scope.workspace_id, phone=phone, source="manual", reason=payload.reason,
        now=system_clock.now(),
    )
    entry = (await session.execute(select(DncEntry).where(DncEntry.phone == phone))).scalar_one()
    await _leads_follow(session, phone)
    return entry


async def _leads_follow(session: AsyncSession, phone: str) -> None:
    """The list is stored first: from then on the gate refuses, whatever happens here."""
    await session.commit()
    await followup.consent_changed(phone, now=system_clock.now())


@router.delete(
    "/compliance/dnc/{entry_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None
)
async def remove_dnc(entry_id: str, session: AsyncSession = Depends(get_session)) -> None:
    """Take back an entry the workspace made itself. **409** for somebody who asked for
    no more calls: that needs their consent, see ``/compliance/dnc/{entry_id}/consent``."""
    entry = await require_scoped(session, DncEntry, entry_id)
    if entry.source.startswith("opt_out"):
        raise HTTPException(
            status.HTTP_409_CONFLICT, "This person asked for no more calls. Record their consent to allow them again."
        )
    phone = entry.phone
    await session.delete(entry)
    await _leads_follow(session, phone)


class FreshConsentIn(BaseModel):
    #: How they agreed.
    method: Literal["written", "spoken", "in_person"]
    #: What they said or wrote, and when. Kept for good.
    evidence: str = Field(min_length=10, max_length=500)


@router.post(
    "/compliance/dnc/{entry_id}/consent", status_code=status.HTTP_204_NO_CONTENT, response_model=None
)
async def record_consent(
    entry_id: str, payload: FreshConsentIn, scope: Scope, session: AsyncSession = Depends(get_session)
) -> None:
    """Somebody who asked for no more calls has agreed to them again.

    Reopens the number for this workspace only. Whoever opted out of the whole
    platform stays opted out.
    """
    entry = await require_scoped(session, DncEntry, entry_id)
    phone = entry.phone
    await suppression.allow_again(
        session, entry, method=payload.method, evidence=payload.evidence, actor=f"user:{scope.user_id}",
        now=system_clock.now(),
    )
    await _leads_follow(session, phone)


# --------------------------------------------------------------------------- #
#  What was decided, and why
# --------------------------------------------------------------------------- #


class AuditOut(_Row):
    id: int
    occurred_at: datetime
    kind: str
    verdict: str
    phone: str
    purpose: str | None
    exempt: bool
    reason_codes: list[str]
    checks: list[dict[str, Any]]
    actor: str
    gate_version: str
    brief_id: str | None
    attempt_id: str | None
    call_id: str | None


@router.get("/compliance/audit", response_model=list[AuditOut])
async def list_audit(
    call_id: str | None = None,
    brief_id: str | None = None,
    verdict: Literal["allow", "defer", "block"] | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
    session: AsyncSession = Depends(get_session),
) -> list[ComplianceAudit]:
    """Every decision about this workspace's calls, newest first."""
    stmt = select(ComplianceAudit).order_by(ComplianceAudit.occurred_at.desc(), ComplianceAudit.id.desc())
    for column, value in (
        (ComplianceAudit.call_id, call_id),
        (ComplianceAudit.brief_id, brief_id),
        (ComplianceAudit.verdict, verdict),
    ):
        if value is not None:
            stmt = stmt.where(column == value)
    return list((await session.execute(stmt.limit(limit).offset(offset))).scalars())


class ConsentOut(_Row):
    id: str
    phone: str
    contact_id: str | None
    #: ``ai_disclosure``, ``recording`` or ``marketing``.
    kind: str
    #: ``notified``, ``not_delivered``, ``granted`` or ``withdrawn``.
    status: str
    method: str | None
    evidence: dict[str, Any]
    recorded_at: datetime


@router.get("/compliance/consents", response_model=list[ConsentOut])
async def list_consents(
    phone: str | None = None,
    limit: Limit = 50,
    offset: Offset = 0,
    session: AsyncSession = Depends(get_session),
) -> list[ConsentRecord]:
    stmt = select(ConsentRecord).order_by(ConsentRecord.recorded_at.desc(), ConsentRecord.id)
    if phone is not None:
        stmt = stmt.where(ConsentRecord.phone == _number(phone))
    return list((await session.execute(stmt.limit(limit).offset(offset))).scalars())


class CheckIn(BaseModel):
    phone: str = Field(max_length=32)
    kind: BriefKind = "scheduled_intent"
    preset: str | None = Field(default=None, max_length=32)
    agent_id: str | None = Field(default=None, max_length=36)
    #: IANA zone of the person called.
    timezone: str | None = Field(default=None, max_length=64)
    disclose_ai: bool = True


class CheckOut(BaseModel):
    verdict: Literal["allow", "defer", "block"]
    reasons: list[str]
    purpose: str | None
    retry_at: datetime | None
    max_duration_s: int | None


@router.post("/compliance/check", response_model=CheckOut)
async def check_number(
    payload: CheckIn, scope: Scope, session: AsyncSession = Depends(get_session)
) -> CheckOut:
    """What the gate would say to this call now. The call itself is decided again."""
    now = system_clock.now()
    if not await ratelimit.hit(
        session, f"compliance_check:{scope.workspace_id}", limit=CHECKS_PER_HOUR, window_s=ratelimit.HOUR_S,
        now=now,
    ):
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, "Too many checks. Try again later.")
    decision = await preview_dial(
        session,
        DialRequest(
            call_id=str(uuid.uuid4()), attempt_id=None, phone=_number(payload.phone), caller_id_number_id=None,
            requested_purpose=None, self_demo=False, workspace_id=scope.workspace_id, user_id=scope.user_id,
            agent_id=payload.agent_id, brief_id=None, contact_id=None, actor=f"user:{scope.user_id}",
            is_admin_actor=False, recipient_tz=payload.timezone, disclose_ai=payload.disclose_ai, window=None,
            now=now, kind=payload.kind, preset=payload.preset,
        ),
    )
    return CheckOut(
        verdict=decision.verdict,
        reasons=[str(reason) for reason in decision.reasons],
        purpose=decision.effective_purpose,
        retry_at=decision.retry_at,
        max_duration_s=decision.max_duration_s,
    )


# --------------------------------------------------------------------------- #
#  Usage
# --------------------------------------------------------------------------- #


class UsageMeter(BaseModel):
    used: float
    #: ``null``: not limited.
    limit: float | None


class UsageClass(BaseModel):
    id: Literal["self", "sandbox", "third_party"]
    calls: UsageMeter
    minutes: UsageMeter
    usd: UsageMeter
    #: The meters that leave no room for another call today.
    reached: list[Literal["calls", "minutes", "usd"]]


class UsageOut(BaseModel):
    #: The IST calendar day that is counted.
    day: date
    resets_at: datetime
    trust_level: str
    dialing_paused: bool
    classes: list[UsageClass]


@router.get("/usage", response_model=UsageOut)
async def usage(scope: Scope, session: AsyncSession = Depends(get_session)) -> UsageOut:
    """Today's use against the caps. A call in progress counts at its full length."""
    now = system_clock.now()
    workspace = (await session.execute(select(Workspace))).scalar_one()
    classes = []
    for name, pool in (
        ("self", UsagePool.SELF), ("sandbox", UsagePool.SANDBOX), ("third_party", UsagePool.APPROVED),
    ):
        if name == "third_party" and workspace.trust_level != TrustLevel.APPROVED:
            continue
        caps = await pools.workspace_caps(session, scope.workspace_id, pool)
        used = {
            category: await pools.total(
                session, category=category, at=now, workspace_id=scope.workspace_id, pool=pool,
                # Browser calls have a cap of their own, only in the sandbox.
                kinds=None if category == UsageCategory.USD or name == "sandbox" else pools.PHONE_KINDS,
            )
            for category in UsageCategory
        }
        calls = costguard.web_calls_per_day() if name == "sandbox" else caps.calls
        room = {
            "calls": calls is None or calls - used[UsageCategory.CALLS] >= 1,
            "minutes": caps.minutes is None or caps.minutes * 60 - used[UsageCategory.SECONDS] >= costguard.MIN_CALL_S,
            "usd": caps.usd is None
            or pools.affordable_seconds(caps.usd - used[UsageCategory.USD]) >= costguard.MIN_CALL_S,
        }
        classes.append(
            UsageClass(
                id=name,
                calls=UsageMeter(
                    used=used[UsageCategory.CALLS],
                    limit=calls,
                ),
                minutes=UsageMeter(used=round(used[UsageCategory.SECONDS] / 60, 2), limit=caps.minutes),
                usd=UsageMeter(used=round(used[UsageCategory.USD], 4), limit=caps.usd),
                reached=[meter for meter, left in room.items() if not left],
            )
        )
    day = ledger_day(now)
    return UsageOut(
        day=day,
        resets_at=datetime.combine(day + timedelta(days=1), time(), LEDGER_TZ),
        trust_level=workspace.trust_level,
        dialing_paused=await brakes.dialing_paused(session),
        classes=classes,
    )


# --------------------------------------------------------------------------- #
#  Platform admin
# --------------------------------------------------------------------------- #

Usd = Annotated[float, Field(ge=0, le=1_000)]


class PoolsIn(BaseModel):
    """USD per day, except ``lifetime``. What is left out keeps its limit."""

    model_config = ConfigDict(extra="forbid")

    self: Usd | None = None
    sandbox: Usd | None = None
    approved: Usd | None = None
    platform: Usd | None = None
    #: What the platform may spend ever, not per day. Raise it after topping up the
    #: phone balance, by at most what was added.
    lifetime: Usd | None = None


class PoolOut(BaseModel):
    limit_usd: float
    #: Includes what is booked for calls in progress.
    used_usd: float


class PoolsOut(BaseModel):
    day: date
    dialing_paused: bool
    #: Who paused or resumed last, when and why.
    dialing: dict[str, Any] | None
    calls: UsageMeter
    pools: dict[str, PoolOut]
    lifetime: PoolOut


async def _pools(session: AsyncSession) -> PoolsOut:
    now = system_clock.now()
    limits = await pools.pool_limits(session)
    state = await pools.flag(session, brakes.PAUSED_FLAG)
    return PoolsOut(
        day=ledger_day(now),
        dialing_paused=await brakes.dialing_paused(session),
        dialing=state if isinstance(state, dict) else None,
        calls=UsageMeter(
            used=await pools.total(session, category=UsageCategory.CALLS, at=now, kinds=pools.PHONE_KINDS),
            limit=costguard.calls_per_day(),
        ),
        pools={
            str(pool): PoolOut(
                limit_usd=limit, used_usd=await pools.total(session, category=UsageCategory.USD, at=now, pool=pool)
            )
            for pool, limit in limits.items()
        },
        lifetime=PoolOut(
            limit_usd=await pools.lifetime_cap(session), used_usd=await pools.lifetime_spent(session)
        ),
    )


@admin_router.get("/pools", response_model=PoolsOut)
async def get_pools(session: AsyncSession = Depends(get_session)) -> PoolsOut:
    """What the platform may spend today, and has."""
    return await _pools(session)


@admin_router.put("/pools", response_model=PoolsOut)
async def set_pools(
    payload: PoolsIn, admin: AdminScope, session: AsyncSession = Depends(get_session)
) -> PoolsOut:
    """Change the platform's budgets, from now on and until changed again."""
    await lock_lines(session)
    wanted, now = payload.model_dump(exclude_none=True), system_clock.now()
    logger.warning("budgets changed by %s: %s", admin.user_id or admin.source, wanted)
    if (lifetime := wanted.pop("lifetime", None)) is not None:
        await brakes.set_flag(session, pools.LIFETIME_FLAG, lifetime, at=now)
    limits = {str(pool): limit for pool, limit in (await pools.pool_limits(session)).items()}
    await brakes.set_flag(session, pools.POOLS_FLAG, limits | wanted, at=now)
    return await _pools(session)


class PauseIn(BaseModel):
    reason: str = Field(default="paused by an admin", min_length=1, max_length=300)


@admin_router.post("/dialing/pause", response_model=PoolsOut)
async def pause_dialing(
    payload: PauseIn, admin: AdminScope, session: AsyncSession = Depends(get_session)
) -> PoolsOut:
    """Stop every new call on the platform. Calls in progress go on."""
    await brakes.pause_dialing(
        session, reason=payload.reason, actor=f"admin:{admin.user_id or admin.source}", at=system_clock.now()
    )
    return await _pools(session)


@admin_router.post("/dialing/resume", response_model=PoolsOut)
async def resume_dialing(admin: AdminScope, session: AsyncSession = Depends(get_session)) -> PoolsOut:
    await brakes.resume_dialing(
        session, actor=f"admin:{admin.user_id or admin.source}", at=system_clock.now()
    )
    return await _pools(session)


class CapsIn(BaseModel):
    """One workspace's limits per day. A field left out falls back to the default."""

    model_config = ConfigDict(extra="forbid")

    calls: int | None = Field(default=None, ge=0, le=10_000)
    minutes: int | None = Field(default=None, ge=0, le=100_000)
    usd: Usd | None = None
    #: Third-party calls at the same moment.
    concurrent: int | None = Field(default=None, ge=0, le=50)


class WorkspaceCaps(BaseModel):
    model_config = ConfigDict(extra="forbid")

    self: CapsIn | None = None
    sandbox: CapsIn | None = None
    approved: CapsIn | None = None


class WorkspaceUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trust_level: TrustLevel | None = None
    #: Replaces the workspace's own caps. ``{}`` goes back to the defaults.
    caps: WorkspaceCaps | None = None


class WorkspaceAdminOut(BaseModel):
    id: str
    name: str
    trust_level: str
    is_active: bool
    caps: dict[str, Any]


@admin_router.patch("/workspaces/{workspace_id}", response_model=WorkspaceAdminOut)
async def update_workspace(
    workspace_id: str, payload: WorkspaceUpdate, admin: AdminScope, session: AsyncSession = Depends(get_session)
) -> WorkspaceAdminOut:
    """Approve or suspend a workspace, and set its caps."""
    workspace = await locate(session, Workspace, workspace_id)
    if workspace is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"workspace {workspace_id} not found")
    key = f"{pools.CAPS_FLAG}{workspace_id}"
    if payload.trust_level is not None:
        workspace.trust_level = payload.trust_level
    if payload.caps is not None:
        await brakes.set_flag(
            session, key, payload.caps.model_dump(exclude_none=True), at=system_clock.now()
        )
    logger.warning(
        "workspace %s changed by %s: %s", workspace_id, admin.user_id or admin.source,
        payload.model_dump(exclude_none=True),
    )
    await session.flush()
    return WorkspaceAdminOut(
        id=workspace.id, name=workspace.name, trust_level=workspace.trust_level, is_active=workspace.is_active,
        caps=await pools.flag(session, key) or {},
    )


class PlatformDncIn(BaseModel):
    phone: str = Field(max_length=32)


class PlatformDncOut(_Row):
    phone: str
    source: str
    call_id: str | None
    workspace_id_origin: str | None
    created_at: datetime
    cleared_at: datetime | None
    cleared_reason: str | None


@admin_router.get("/platform-dnc", response_model=list[PlatformDncOut])
async def list_platform_dnc(
    phone: str | None = None,
    include_cleared: bool = False,
    limit: Limit = 100,
    offset: Offset = 0,
    session: AsyncSession = Depends(get_session),
) -> list[PlatformDnc]:
    """Numbers nobody on the platform may call."""
    stmt = select(PlatformDnc).order_by(PlatformDnc.created_at.desc(), PlatformDnc.phone)
    if phone is not None:
        stmt = stmt.where(PlatformDnc.phone == _number(phone))
    if not include_cleared:
        stmt = stmt.where(PlatformDnc.cleared_at.is_(None))
    return list((await session.execute(stmt.limit(limit).offset(offset))).scalars())


@admin_router.post("/platform-dnc", response_model=PlatformDncOut, status_code=status.HTTP_201_CREATED)
async def add_platform_dnc(
    payload: PlatformDncIn, session: AsyncSession = Depends(get_session)
) -> PlatformDnc:
    """Stop all calls to a number, and cancel the planned ones."""
    phone, now = _number(payload.phone), system_clock.now()
    await lock_lines(session)
    await suppression.block_platform(session, phone, source="admin", now=now)
    await session.commit()
    await suppression.cancel_everywhere(phone, now=now)
    return (await session.execute(select(PlatformDnc).where(PlatformDnc.phone == phone))).scalar_one()


@admin_router.delete("/platform-dnc/{phone}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def clear_platform_dnc(
    phone: str,
    admin: AdminScope,
    reason: Annotated[str, Query(min_length=3, max_length=300)],
    session: AsyncSession = Depends(get_session),
) -> None:
    """Allow calls to a number again. Say why: the person had asked for none."""
    by = admin.user_id or admin.source
    if not await suppression.clear_platform(
        session, _number(phone), reason=f"admin:{by}: {reason}", now=system_clock.now()
    ):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"{phone} is not on the list")


class DndImportOut(BaseModel):
    source: str
    imported: int
    #: Lines that are not phone numbers.
    invalid: int
    #: Numbers of earlier files that are not in this one.
    removed: int


@admin_router.post(
    "/dnd/import",
    response_model=DndImportOut,
    openapi_extra={"requestBody": {"required": True, "content": {"text/csv": {"schema": {"type": "string"}}}}},
)
async def import_dnd(
    request: Request,
    file_date: date,
    replace: bool = True,
    session: AsyncSession = Depends(get_session),
) -> DndImportOut:
    """Load the DND register (TRAI NCPR) from ``phone[,preference]`` lines, streamed.

    All of it or nothing. ``replace`` drops numbers that left the register.
    """
    source = f"ncpr_file:{file_date.isoformat()}"
    try:
        done = await suppression.import_dnd(
            session, _lines(request), source=source, replace=replace, now=system_clock.now()
        )
    except UnicodeDecodeError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The file is not UTF-8 text.") from exc
    if not done.imported:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "The file has no valid phone number; nothing was changed.")
    logger.warning("DND register %s: %d imported, %d removed", source, done.imported, done.removed)
    return DndImportOut(source=source, imported=done.imported, invalid=done.invalid, removed=done.removed)


async def _lines(request: Request) -> AsyncIterator[str]:
    rest = b""
    async for chunk in request.stream():
        *whole, rest = (rest + chunk).split(b"\n")
        if len(rest) > 10_000:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "The file is not a list of numbers.")
        for line in whole:
            yield line.decode()
    yield rest.decode()


# --------------------------------------------------------------------------- #
#  The worker, during a call
# --------------------------------------------------------------------------- #


class DisclosureOut(BaseModel):
    status: Literal["recorded", "duplicate"]


@internal_router.post("/calls/{call_id}/disclosure-completed", response_model=DisclosureOut)
async def disclosure_completed(call: WorkerCall) -> DisclosureOut:
    """The AI disclosure played to its end, and the person heard it."""
    async with session_scope() as session:
        locked = await get_scoped(session, type(call), call.id, for_update=True)
        new = locked is not None and await disclosure.completed(session, locked, at=system_clock.now())
    return DisclosureOut(status="recorded" if new else "duplicate")


class TransferIn(BaseModel):
    #: A label: ``owner``, ``helpline`` or ``front_desk``. Never a number.
    destination: str = Field(max_length=64)


class TransferOut(BaseModel):
    allowed: bool
    audit_id: int
    #: For SIP, not for the model. Null unless allowed.
    destination_e164: str | None
    reasons: list[str]


@internal_router.post("/calls/{call_id}/transfer", response_model=TransferOut)
async def approve_transfer(call: WorkerCall, payload: TransferIn) -> TransferOut:
    """Decide a transfer. Answers after the decision is stored."""
    async with session_scope() as session:
        decision = await can_transfer(session, call, payload.destination, now=system_clock.now())
    return TransferOut(
        allowed=decision.allowed,
        audit_id=decision.audit_id,
        destination_e164=decision.destination_e164,
        reasons=[str(reason) for reason in decision.reasons],
    )


class TransferFailedIn(BaseModel):
    audit_id: int
    error: str = Field(default="", max_length=200)


class TransferFailedOut(BaseModel):
    status: Literal["recorded"]


@internal_router.post("/calls/{call_id}/transfer-failed", response_model=TransferFailedOut)
async def report_failed_transfer(call: WorkerCall, payload: TransferFailedIn) -> TransferFailedOut:
    """The carrier did not carry out a transfer that was allowed."""
    async with session_scope() as session:
        if not await transfer_failed(session, call, payload.audit_id, error=payload.error, now=system_clock.now()):
            raise HTTPException(status.HTTP_404_NOT_FOUND, "this call has no such transfer")
    return TransferFailedOut(status="recorded")


class OptOutIn(BaseModel):
    call_id: str = Field(max_length=36)
    #: False: they asked for no more calls but did not answer the question.
    confirmed: bool
    #: What the agent asked, and what the person said next, from the transcript.
    question: str = Field(default="", max_length=1_000)
    reply: str = Field(default="", max_length=2_000)


class OptOutOut(BaseModel):
    #: ``platform``: nobody calls this number again. ``workspace``: this workspace does not.
    scope: Literal["platform", "workspace"]


@internal_router.post("/optout", response_model=OptOutOut)
async def opt_out(
    payload: OptOutIn,
    session: AsyncSession = Depends(get_session),
    x_call_token: Annotated[str | None, Header()] = None,
) -> OptOutOut:
    """The person on the call wants no more calls. Their reply is judged here."""
    call = await require_call(payload.call_id, session, x_call_token)
    try:
        everywhere = await suppression.opt_out(
            call.id, confirmed=payload.confirmed, question=payload.question, reply=payload.reply,
            now=system_clock.now(),
        )
    except suppression.NoNumber as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    return OptOutOut(scope="platform" if everywhere else "workspace")


class ReconsentIn(BaseModel):
    call_id: str = Field(max_length=36)
    #: What the agent asked, and what the person said next, from the transcript.
    question: str = Field(max_length=1_000)
    reply: str = Field(max_length=2_000)


class ReconsentOut(BaseModel):
    status: Literal["recorded"]


@internal_router.post("/reconsent", response_model=ReconsentOut)
async def consent_again(
    payload: ReconsentIn,
    session: AsyncSession = Depends(get_session),
    x_call_token: Annotated[str | None, Header()] = None,
) -> ReconsentOut:
    """Somebody who had stopped our calls rang the shared number and wants them again.
    Their reply is judged here, and only to our own question (§6.3)."""
    call = await require_call(payload.call_id, session, x_call_token)
    if (call.call_metadata or {}).get("route") != "info":
        raise HTTPException(status.HTTP_403_FORBIDDEN, "only a call to the platform's own agent can do this")
    if not reconsent.agrees(payload.question, payload.reply):
        raise HTTPException(422, "that is not a clear yes to the question")
    try:
        recorded = await suppression.consent_again(
            call.id, question=payload.question, reply=payload.reply, now=system_clock.now()
        )
    except suppression.NoNumber as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    if not recorded:
        raise HTTPException(422, "that is not a clear yes to the question")
    return ReconsentOut(status="recorded")
