"""Documents, pages and FAQs that agents answer from (ARCHITECTURE §11.2 B1, §12). B1's file."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, File, Form, Query, UploadFile

from control_plane.api.deps import Scope
from control_plane.api.unbuilt import todo, unbuilt
from control_plane.knowledge.schemas import (
    FactSheetOut,
    FactSheetUpdate,
    FaqSource,
    SearchIn,
    SearchOut,
    SourceOut,
    UrlSource,
)

router = APIRouter(prefix="/knowledge", tags=["knowledge"])


@router.get("/sources", response_model=list[SourceOut])
@unbuilt
async def list_sources(scope: Scope, agent_id: str | None = Query(default=None, max_length=36)) -> Any:
    todo()


@router.post("/sources/file", response_model=SourceOut, status_code=202)
@unbuilt
async def upload_file(
    scope: Scope, file: UploadFile = File(...), agent_id: str | None = Form(default=None, max_length=36)
) -> Any:
    """PDF, Word, text or Markdown. 413 when it is too large, 409 when there are too many."""
    todo()


@router.post("/sources/url", response_model=SourceOut, status_code=202)
@unbuilt
async def add_url(payload: UrlSource, scope: Scope) -> Any:
    """Read one public page. Only through ``core.utils.outbound``."""
    todo()


@router.post("/sources/faq", response_model=SourceOut, status_code=202)
@unbuilt
async def add_faq(payload: FaqSource, scope: Scope) -> Any:
    todo()


@router.get("/sources/{source_id}", response_model=SourceOut)
@unbuilt
async def get_source(source_id: str, scope: Scope) -> Any:
    todo()


@router.post("/sources/{source_id}/refresh", response_model=SourceOut, status_code=202)
@unbuilt
async def refresh_source(source_id: str, scope: Scope) -> Any:
    """Read a page again, or try a failed source again."""
    todo()


@router.delete("/sources/{source_id}", response_model=None, status_code=204)
@unbuilt
async def delete_source(source_id: str, scope: Scope) -> None:
    todo()


@router.post("/search", response_model=SearchOut)
@unbuilt
async def try_search(payload: SearchIn, scope: Scope) -> Any:
    """What an agent would find for a question."""
    todo()


@router.get("/fact-sheets/{agent_id}", response_model=FactSheetOut)
@unbuilt
async def get_fact_sheet(agent_id: str, scope: Scope) -> Any:
    todo()


@router.put("/fact-sheets/{agent_id}", response_model=FactSheetOut)
@unbuilt
async def update_fact_sheet(agent_id: str, payload: FactSheetUpdate, scope: Scope) -> Any:
    todo()


@router.post("/fact-sheets/{agent_id}/draft", response_model=FactSheetOut)
@unbuilt
async def draft_fact_sheet(agent_id: str, scope: Scope) -> Any:
    """Let the model write a draft from the sources. Calls go on using the approved text."""
    todo()
