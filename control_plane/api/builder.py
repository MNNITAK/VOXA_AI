"""The agent builder and its quality check (ARCHITECTURE §11.2 B2, §12). B2's file."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import Scope
from control_plane.builder import callers, draft, quality, templates
from control_plane.builder.schemas import (
    BuilderTemplate,
    DraftOut,
    PersonaOut,
    QualityCheckCreate,
    QualityCheckDetail,
    QualityCheckOut,
    WizardAnswers,
)
from control_plane.db.models import SimRun
from control_plane.db.session import get_session

router = APIRouter(prefix="/builder", tags=["builder"])


@router.get("/templates", response_model=list[BuilderTemplate])
async def list_templates() -> list[BuilderTemplate]:
    return templates.templates()


@router.post("/draft", response_model=DraftOut)
async def draft_agent(payload: WizardAnswers, scope: Scope) -> DraftOut:
    """Write an agent from the answers. Saves nothing. 429 when the day's drafts are used."""
    try:
        config, notes, left = await draft.write_draft(payload)
    except draft.DraftLimitReached:
        raise HTTPException(429, "You have used today's drafts. Edit the last one, or come back tomorrow.") from None
    return DraftOut(config=config, notes=notes, drafts_left_today=left)


@router.get("/personas", response_model=list[PersonaOut])
async def list_personas() -> list[PersonaOut]:
    """The simulated callers there are."""
    return callers.personas()


@router.get("/quality-checks", response_model=list[QualityCheckOut])
async def list_quality_checks(
    scope: Scope,
    agent_id: str | None = Query(default=None, max_length=36),
    session: AsyncSession = Depends(get_session),
) -> list[SimRun]:
    return await quality.recent(session, agent_id)


@router.post("/quality-checks", response_model=QualityCheckOut, status_code=202)
async def start_quality_check(
    payload: QualityCheckCreate, scope: Scope, session: AsyncSession = Depends(get_session)
) -> SimRun:
    """Run simulated calls in the background. 409 while another one runs, 429 at the day's limit."""
    try:
        return await quality.start(session, payload)
    except quality.UnknownPersona as exc:
        raise HTTPException(422, str(exc)) from None
    except quality.AlreadyRunning:
        raise HTTPException(409, "A quality check is already running. Wait for it, or cancel it.") from None
    except quality.CheckLimitReached:
        raise HTTPException(429, "You have used today's quality checks. Come back tomorrow.") from None


@router.get("/quality-checks/{check_id}", response_model=QualityCheckDetail)
async def get_quality_check(
    check_id: str, scope: Scope, session: AsyncSession = Depends(get_session)
) -> QualityCheckDetail:
    return await quality.detail(session, check_id)


@router.post("/quality-checks/{check_id}/cancel", response_model=QualityCheckOut)
async def cancel_quality_check(
    check_id: str, scope: Scope, session: AsyncSession = Depends(get_session)
) -> SimRun:
    return await quality.cancel(session, check_id)
