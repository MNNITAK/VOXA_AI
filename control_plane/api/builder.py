"""The agent builder and its quality check (ARCHITECTURE §11.2 B2, §12). B2's file."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query

from control_plane.api.deps import Scope
from control_plane.api.unbuilt import todo, unbuilt
from control_plane.builder.schemas import (
    BuilderTemplate,
    DraftOut,
    PersonaOut,
    QualityCheckCreate,
    QualityCheckDetail,
    QualityCheckOut,
    WizardAnswers,
)

router = APIRouter(prefix="/builder", tags=["builder"])


@router.get("/templates", response_model=list[BuilderTemplate])
@unbuilt
async def list_templates() -> Any:
    todo()


@router.post("/draft", response_model=DraftOut)
@unbuilt
async def draft_agent(payload: WizardAnswers, scope: Scope) -> Any:
    """Write an agent from the answers. Saves nothing. 429 when the day's drafts are used."""
    todo()


@router.get("/personas", response_model=list[PersonaOut])
@unbuilt
async def list_personas() -> Any:
    """The simulated callers there are."""
    todo()


@router.get("/quality-checks", response_model=list[QualityCheckOut])
@unbuilt
async def list_quality_checks(
    scope: Scope, agent_id: str | None = Query(default=None, max_length=36)
) -> Any:
    todo()


@router.post("/quality-checks", response_model=QualityCheckOut, status_code=202)
@unbuilt
async def start_quality_check(payload: QualityCheckCreate, scope: Scope) -> Any:
    """Run simulated calls in the background. 409 while another one runs, 429 at the day's limit."""
    todo()


@router.get("/quality-checks/{check_id}", response_model=QualityCheckDetail)
@unbuilt
async def get_quality_check(check_id: str, scope: Scope) -> Any:
    todo()


@router.post("/quality-checks/{check_id}/cancel", response_model=QualityCheckOut)
@unbuilt
async def cancel_quality_check(check_id: str, scope: Scope) -> Any:
    todo()
