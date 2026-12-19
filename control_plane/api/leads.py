"""Leads and the rules they are scored by (ARCHITECTURE §11.2 B3, §12). B3's file.

``call-now`` and ``schedule`` come with B4, in a file of its own.
"""

from __future__ import annotations

from typing import Any, Literal

from fastapi import APIRouter, File, Query, UploadFile
from fastapi.responses import StreamingResponse

from control_plane.api.deps import Scope
from control_plane.api.unbuilt import todo, unbuilt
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
from core.config.enums import LeadStage, LeadTemperature

router = APIRouter(prefix="/leads", tags=["leads"])


@router.get("", response_model=LeadList)
@unbuilt
async def list_leads(
    scope: Scope,
    stage: LeadStage | None = None,
    temperature: LeadTemperature | None = None,
    tag: str | None = Query(default=None, max_length=64),
    search: str | None = Query(default=None, max_length=100, description="Name or phone number."),
    demo: bool = Query(default=False, description="Self-demo leads instead of real ones."),
    sort: Literal["score", "recent", "next_followup"] = "score",
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
) -> Any:
    todo()


# Fixed paths before ``/{lead_id}``.


@router.get("/policy", response_model=LeadPolicyIO)
@unbuilt
async def get_policy(scope: Scope) -> Any:
    """How leads are scored and followed up. The defaults until somebody changes them."""
    todo()


@router.put("/policy", response_model=LeadPolicyIO)
@unbuilt
async def set_policy(payload: LeadPolicyIO, scope: Scope) -> Any:
    """Changed weights score the open leads again, in the background."""
    todo()


@router.get("/export", response_class=StreamingResponse)
@unbuilt
async def export_leads(scope: Scope, demo: bool = False) -> Any:
    """CSV. Cells that a spreadsheet would run as a formula are made harmless."""
    todo()


@router.post("/import", response_model=ImportOut)
@unbuilt
async def import_leads(scope: Scope, file: UploadFile = File(...)) -> Any:
    """CSV with ``phone`` and optionally ``name``, ``stage``, ``tags``, ``notes``. Calls nobody."""
    todo()


@router.get("/{lead_id}", response_model=LeadDetail)
@unbuilt
async def get_lead(lead_id: str, scope: Scope) -> Any:
    todo()


@router.patch("/{lead_id}", response_model=LeadDetail)
@unbuilt
async def update_lead(lead_id: str, payload: LeadUpdate, scope: Scope) -> Any:
    todo()


@router.post("/{lead_id}/mark-lost", response_model=LeadDetail)
@unbuilt
async def mark_lost(lead_id: str, payload: MarkLost, scope: Scope) -> Any:
    """Close it. Nobody calls it again on their own."""
    todo()


@router.get("/{lead_id}/scores", response_model=list[ScoreOut])
@unbuilt
async def list_scores(lead_id: str, scope: Scope) -> Any:
    """Every score it had, latest first, and what each came from."""
    todo()


@router.get("/{lead_id}/timeline", response_model=list[TimelineItem])
@unbuilt
async def get_timeline(lead_id: str, scope: Scope) -> Any:
    todo()
