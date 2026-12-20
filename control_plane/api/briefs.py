"""Call Briefs (ARCHITECTURE §4, §12): what to call about, when, and how it went.

No route here dials. They write rows; the scheduler and the compliance gate
decide what becomes a call.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import Scope
from control_plane.briefs import service
from control_plane.briefs.presets import PRESETS, Preset
from control_plane.briefs.why import Why, explain
from control_plane.db.models import BriefAttempt, CallBrief
from control_plane.db.session import get_session
from control_plane.scheduler.dialer import fire_now
from control_plane.tenancy.queries import NotFound, require_scoped
from core.briefs.contract import (
    BriefConstraints,
    BriefContext,
    BriefCreate,
    BriefKind,
    BriefSchedule,
    BriefStatus,
    BriefTarget,
    CaptureSpec,
    OnComplete,
    PersonaOverride,
    SuccessCriteria,
)
from core.utils.jsonsafe import json_safe
from core.utils.clock import system_clock

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/briefs", tags=["briefs"])

MAX_BULK = 500


class BriefOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    kind: str
    preset: str | None
    status: str
    paused_at: datetime | None
    requested_purpose: str | None
    self_demo: bool
    is_series: bool
    parent_brief_id: str | None
    campaign_id: str | None
    agent_id: str | None
    contact_id: str | None
    target_phone: str
    target_name: str | None
    run_at: datetime | None
    next_attempt_at: datetime | None
    tz: str | None
    recurrence: str | None
    expires_at: datetime | None
    attempts_made: int
    retry_max: int
    outcome: str | None
    failure_reason: str | None
    completed_at: datetime | None
    cancelled_at: datetime | None
    created_by: str
    created_at: datetime
    updated_at: datetime
    #: Send it back with ``PATCH``.
    version: int


class BriefDetail(BriefOut):
    spec: dict[str, Any]
    #: A ``BriefResult`` once the call has been analysed.
    result: dict[str, Any] | None
    idempotency_key: str | None
    #: What stopped it, or will stop it as things are. Null: nothing does.
    why: Why | None = None


class BriefPage(BaseModel):
    items: list[BriefOut]
    total: int
    limit: int
    offset: int


class AttemptOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    attempt_no: int
    call_id: str | None
    state: str
    effective_purpose: str | None
    call_status: str | None
    sip_status_code: int | None
    answered_at: datetime | None
    ended_at: datetime | None
    error: str | None
    created_at: datetime


class BriefUpdate(BaseModel):
    """Each field given replaces that whole part of the brief."""

    model_config = ConfigDict(extra="forbid")

    version: int
    preset: str | None = None
    target: BriefTarget | None = None
    agent_id: str | None = None
    persona_override: PersonaOverride | None = None
    objective: str | None = Field(None, min_length=1, max_length=2000)
    context: BriefContext | None = None
    constraints: BriefConstraints | None = None
    capture: CaptureSpec | None = None
    success_criteria: SuccessCriteria | None = None
    schedule: BriefSchedule | None = None
    on_complete: list[OnComplete] | None = None
    self_demo: bool | None = None


#: May be set to null; for the others null means nothing.
_CLEARABLE = {"preset", "agent_id", "persona_override", "success_criteria"}


class BulkCreate(BaseModel):
    #: ``BriefCreate`` objects, checked one by one so that a bad row stops only itself.
    briefs: list[dict[str, Any]] = Field(min_length=1, max_length=MAX_BULK)
    schedule: bool = False


class BulkItem(BaseModel):
    index: int
    status: str  # created / existing / rejected
    brief_id: str | None = None
    error: str | None = None


class BulkResult(BaseModel):
    created: int
    existing: int
    rejected: int
    items: list[BulkItem]


async def _detail(session: AsyncSession, brief: CallBrief) -> BriefDetail:
    why = await explain(session, brief, now=system_clock.now())
    return BriefDetail.model_validate(brief).model_copy(update={"why": why})


def _refused(exc: Exception) -> HTTPException:
    code = status.HTTP_409_CONFLICT if isinstance(exc, service.Conflict) else status.HTTP_400_BAD_REQUEST
    return HTTPException(code, str(exc))


_REFUSALS = (service.Conflict, service.Invalid)


@router.get("/presets", response_model=list[Preset])
async def list_presets() -> tuple[Preset, ...]:
    return PRESETS


@router.post("", response_model=BriefDetail, status_code=status.HTTP_201_CREATED,
             responses={200: {"description": "Created before with the same idempotency key"},
                        409: {"description": "The idempotency key belongs to a different brief"}})
async def create_brief(
    payload: BriefCreate,
    scope: Scope,
    response: Response,
    schedule: bool = Query(False, description="Schedule it at once instead of leaving a draft"),
    session: AsyncSession = Depends(get_session),
) -> BriefDetail:
    """A draft, or with ``?schedule=true`` a scheduled brief. Never a call by itself."""
    try:
        brief, created = await service.create(session, payload, user_id=scope.user_id, schedule=schedule)
    except _REFUSALS as exc:
        raise _refused(exc) from exc
    if not created:
        response.status_code = status.HTTP_200_OK
    await session.refresh(brief)
    return await _detail(session, brief)


@router.post("/bulk", response_model=BulkResult)
async def create_bulk(
    payload: BulkCreate, scope: Scope, session: AsyncSession = Depends(get_session)
) -> BulkResult:
    """Up to 500 briefs. Each row is created or rejected by itself."""
    if sum(service.count_actions(row.get("on_complete")) for row in payload.briefs) > service.MAX_BULK_ACTIONS:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"A request may have at most {service.MAX_BULK_ACTIONS} on_complete actions. Please split it.",
        )
    items: list[BulkItem] = []
    await service.lock_keys(session, (row.get("idempotency_key") for row in payload.briefs))
    for index, row in enumerate(payload.briefs):
        try:
            spec = BriefCreate.model_validate(row)
            async with session.begin_nested():
                brief, created = await service.create(
                    session, spec, user_id=scope.user_id, schedule=payload.schedule
                )
            items.append(BulkItem(index=index, status="created" if created else "existing", brief_id=brief.id))
        except ValidationError as exc:
            first = exc.errors(include_url=False, include_input=False, include_context=False)[0]
            where = json_safe(".".join(map(str, first["loc"])))
            items.append(BulkItem(index=index, status="rejected", error=f"{where}: {first['msg']}"))
        except (*_REFUSALS, NotFound) as exc:
            items.append(BulkItem(index=index, status="rejected", error=str(exc)))
        except (DataError, IntegrityError, OverflowError) as exc:
            # Its savepoint is gone. The message may quote the row, so it stays out of the log.
            logger.warning("bulk brief %d could not be stored: %s", index, type(exc).__name__)
            items.append(BulkItem(index=index, status="rejected", error="this row could not be stored"))
    count = {name: sum(i.status == name for i in items) for name in ("created", "existing", "rejected")}
    return BulkResult(**count, items=items)


@router.get("", response_model=BriefPage)
async def list_briefs(
    brief_status: BriefStatus | None = Query(None, alias="status"),
    kind: BriefKind | None = None,
    campaign_id: str | None = None,
    contact_id: str | None = None,
    parent_brief_id: str | None = None,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    filters = [
        column == value
        for column, value in (
            (CallBrief.status, brief_status),
            (CallBrief.kind, kind),
            (CallBrief.campaign_id, campaign_id),
            (CallBrief.contact_id, contact_id),
            (CallBrief.parent_brief_id, parent_brief_id),
        )
        if value is not None
    ]
    total = (await session.execute(select(func.count(CallBrief.id)).where(*filters))).scalar_one()
    rows = await session.execute(
        select(CallBrief)
        .where(*filters)
        .order_by(CallBrief.created_at.desc(), CallBrief.id)
        .limit(limit)
        .offset(offset)
    )
    return {"items": rows.scalars().all(), "total": total, "limit": limit, "offset": offset}


@router.get("/{brief_id}", response_model=BriefDetail)
async def get_brief(brief_id: str, session: AsyncSession = Depends(get_session)) -> BriefDetail:
    return await _detail(session, await require_scoped(session, CallBrief, brief_id))


@router.patch("/{brief_id}", response_model=BriefDetail)
async def update_brief(
    brief_id: str, payload: BriefUpdate, session: AsyncSession = Depends(get_session)
) -> BriefDetail:
    """Change a draft or a scheduled brief. 409 if someone changed it since ``version``."""
    changes = {
        name: getattr(payload, name)
        for name in payload.model_fields_set - {"version"}
        if getattr(payload, name) is not None or name in _CLEARABLE
    }
    try:
        brief = await service.update(session, brief_id, changes, version=payload.version)
    except ValidationError as exc:
        raise RequestValidationError(jsonable_encoder(exc.errors(include_url=False, include_context=False))) from exc
    except _REFUSALS as exc:
        raise _refused(exc) from exc
    await session.refresh(brief)
    return await _detail(session, brief)


async def _steer(session: AsyncSession, work: Any) -> CallBrief:
    try:
        brief = await work
    except _REFUSALS as exc:
        raise _refused(exc) from exc
    await session.flush()
    await session.refresh(brief)
    return brief


@router.post("/{brief_id}/schedule", response_model=BriefDetail)
async def schedule_brief(brief_id: str, session: AsyncSession = Depends(get_session)) -> BriefDetail:
    return await _detail(session, await _steer(session, service.schedule(session, brief_id)))


@router.post("/{brief_id}/pause", response_model=BriefDetail)
async def pause_brief(brief_id: str, session: AsyncSession = Depends(get_session)) -> BriefDetail:
    return await _detail(session, await _steer(session, service.pause(session, brief_id)))


@router.post("/{brief_id}/resume", response_model=BriefDetail)
async def resume_brief(brief_id: str, session: AsyncSession = Depends(get_session)) -> BriefDetail:
    return await _detail(session, await _steer(session, service.resume(session, brief_id)))


@router.post("/{brief_id}/cancel", response_model=BriefDetail)
async def cancel_brief(brief_id: str, session: AsyncSession = Depends(get_session)) -> BriefDetail:
    """Also hangs up a call that is ringing or in progress."""
    return await _detail(session, await _steer(session, service.cancel(session, brief_id)))


@router.post("/{brief_id}/run-now", response_model=BriefDetail)
async def run_brief_now(brief_id: str, session: AsyncSession = Depends(get_session)) -> BriefDetail:
    """Dial it now, outside its own window too. The compliance gate still decides,
    and with every line busy it waits for the next free one."""
    brief = await _steer(session, service.run_now(session, brief_id))
    await session.commit()
    await fire_now(brief_id)
    await session.refresh(brief)
    return await _detail(session, brief)


@router.post("/{brief_id}/rerun", response_model=BriefDetail, status_code=status.HTTP_201_CREATED)
async def rerun_brief(
    brief_id: str, scope: Scope, response: Response, session: AsyncSession = Depends(get_session)
) -> BriefDetail:
    """A new brief with the same content, due now. 200 if one is already under way."""
    try:
        brief, created = await service.rerun(session, brief_id, user_id=scope.user_id)
    except _REFUSALS as exc:
        raise _refused(exc) from exc
    if not created:
        response.status_code = status.HTTP_200_OK
    await session.refresh(brief)
    return await _detail(session, brief)


@router.get("/{brief_id}/attempts", response_model=list[AttemptOut])
async def list_attempts(brief_id: str, session: AsyncSession = Depends(get_session)) -> list[BriefAttempt]:
    return list(await service.attempts(session, brief_id))
