"""Leads and the rules they are scored by (ARCHITECTURE §11.2 B3, §12). B3's file.

``call-now`` and ``schedule`` are in ``lead_actions.py`` (B4).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import Scope
from control_plane.db.models import Contact, Lead
from control_plane.db.session import get_session
from control_plane.jobs.queue import enqueue
from control_plane.leads import calls, csvio, followup, queries, service
from control_plane.leads.feature import RESCORE_ALL_JOB
from control_plane.leads.followup_feature import STOP_ALL_JOB
from control_plane.leads.schemas import (
    ImportOut,
    LeadDetail,
    LeadList,
    LeadPolicyIO,
    LeadUpdate,
    MarkLost,
    ScoreOut,
    TimelineItem,
)
from control_plane.tenancy.queries import require_scoped
from core.config.enums import FollowUpState, LeadStage, LeadTemperature
from core.config.settings import get_settings
from core.utils.clock import system_clock

Session = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(prefix="/leads", tags=["leads"])


@router.get("", response_model=LeadList)
async def list_leads(
    scope: Scope,
    session: Session,
    stage: LeadStage | None = None,
    temperature: LeadTemperature | None = None,
    tag: str | None = Query(default=None, max_length=64),
    search: str | None = Query(default=None, max_length=100, description="Name or phone number."),
    demo: bool = Query(default=False, description="Self-demo leads instead of real ones."),
    sort: Literal["score", "recent", "next_followup"] = "score",
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> Any:
    items, total = await queries.page(
        session, stage=stage, temperature=temperature, tag=tag, search=search, demo=demo, sort=sort,
        limit=limit, offset=offset,
    )
    return LeadList(items=items, total=total)


# Fixed paths before ``/{lead_id}``.


@router.get("/policy", response_model=LeadPolicyIO)
async def get_policy(scope: Scope, session: Session) -> Any:
    """How leads are scored and followed up. The defaults until somebody changes them."""
    return await service.get_policy(session)


@router.put("/policy", response_model=LeadPolicyIO)
async def set_policy(payload: LeadPolicyIO, scope: Scope, session: Session) -> Any:
    """Changed weights score the open leads again, in the background. Follow-up is off until
    it is switched on here; switching it off cancels the recalls that wait."""
    before, now = await service.set_policy(session, payload), system_clock.now()
    if before.scoring != payload.scoring:
        await enqueue(session, RESCORE_ALL_JOB, {}, key=f"rescore-all:{uuid.uuid4()}", run_at=now, priority=200)
    if before.followup.enabled and not payload.followup.enabled:
        await enqueue(session, STOP_ALL_JOB, {}, key=f"followup-stop:{uuid.uuid4()}", run_at=now, priority=10)
    return payload


@router.get("/export", response_class=StreamingResponse)
async def export_leads(scope: Scope, session: Session, demo: bool = False) -> Any:
    """CSV. Cells that a spreadsheet would run as a formula are made harmless."""
    return StreamingResponse(
        iter(await csvio.export(session, demo=demo)),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="leads.csv"'},
    )


@router.post("/import", response_model=ImportOut)
async def import_leads(scope: Scope, session: Session, file: UploadFile = File(...)) -> Any:
    """CSV with ``phone`` and optionally ``name``, ``stage``, ``tags``, ``notes``. Calls nobody."""
    raw = await file.read(csvio.MAX_BYTES + 1)
    if len(raw) > csvio.MAX_BYTES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "the file is larger than 5 MB")
    try:
        rows, rejected = csvio.read(raw, max_rows=get_settings().leads_import_max_rows)
    except csvio.BadFile as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None
    done, moved = await csvio.store(session, rows, rejected, (await service.get_policy(session)).scoring)
    await session.commit()
    for lead_id in moved:
        await followup.sweep(lead_id, now=system_clock.now())
    return done


@router.get("/{lead_id}", response_model=LeadDetail)
async def get_lead(lead_id: str, scope: Scope, session: Session) -> Any:
    return await queries.detail(session, await require_scoped(session, Lead, lead_id))


@router.patch("/{lead_id}", response_model=LeadDetail)
async def update_lead(lead_id: str, payload: LeadUpdate, scope: Scope, session: Session) -> Any:
    lead = await service.lock(session, lead_id)
    changes: dict[str, Any] = {}
    if payload.notes is not None and payload.notes != lead.notes:
        lead.notes = payload.notes
        changes["notes"] = True  # what they say stays here
    if payload.tags is not None:
        tags = list(dict.fromkeys(tag.strip()[:64] for tag in payload.tags if tag.strip()))
        if tags != lead.tags:
            lead.tags = changes["tags"] = tags
    moved = payload.stage is not None and service.set_stage(lead, payload.stage, now=system_clock.now())
    if moved:
        changes["stage"] = str(payload.stage)
    if payload.followup_state is not None and payload.followup_state != lead.followup_state:
        if payload.followup_state == FollowUpState.ACTIVE:
            if lead.stage in service.DONE:
                raise HTTPException(
                    status.HTTP_409_CONFLICT, "this lead is booked or closed; move it to another stage first"
                )
            if await calls.opted_out(session, await require_scoped(session, Contact, lead.contact_id)):
                raise HTTPException(status.HTTP_409_CONFLICT, "this person asked not to be called")
        if payload.followup_state == FollowUpState.PAUSED:
            service.pause_followups(lead)
        else:
            lead.followup_state = payload.followup_state
        changes["followup_state"] = str(payload.followup_state)
    return await _changed(session, lead, changes, moved=moved)


@router.post("/{lead_id}/mark-lost", response_model=LeadDetail)
async def mark_lost(lead_id: str, payload: MarkLost, scope: Scope, session: Session) -> Any:
    """Close it. Nobody calls it again on their own."""
    lead = await service.lock(session, lead_id)
    moved = service.set_stage(lead, LeadStage.LOST, reason=payload.reason, now=system_clock.now())
    changes = {"stage": str(LeadStage.LOST), "lost_reason": payload.reason} if moved else {}
    return await _changed(session, lead, changes, moved=moved)


async def _changed(session: AsyncSession, lead: Lead, changes: dict[str, Any], *, moved: bool) -> LeadDetail:
    if moved:
        await service.stage_changed(session, lead, (await service.get_policy(session)).scoring)
    if changes:
        await service.updated(session, lead, changes)
    now = system_clock.now()
    if moved or "followup_state" in changes:
        await followup.review(session, lead, now=now, fresh=changes.get("followup_state") == FollowUpState.ACTIVE)
        await session.commit()
        await followup.sweep(lead.id, now=now)
    return await queries.detail(session, lead)


@router.get("/{lead_id}/scores", response_model=list[ScoreOut])
async def list_scores(lead_id: str, scope: Scope, session: Session) -> Any:
    """Every score it had, latest first, and what each came from."""
    await require_scoped(session, Lead, lead_id)
    return await queries.scores(session, lead_id)


@router.get("/{lead_id}/timeline", response_model=list[TimelineItem])
async def get_timeline(lead_id: str, scope: Scope, session: Session) -> Any:
    return await queries.timeline(session, await require_scoped(session, Lead, lead_id))
