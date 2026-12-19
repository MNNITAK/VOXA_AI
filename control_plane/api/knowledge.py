"""Documents, pages and FAQs that agents answer from (ARCHITECTURE §11.2 B1, §12). B1's file."""

from __future__ import annotations

import logging
from dataclasses import asdict
from typing import Any

import httpx
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import Scope
from control_plane.db.models import KnowledgeSource
from control_plane.db.session import get_session, session_scope
from control_plane.knowledge import fetch, service
from control_plane.knowledge.extract import Unreadable, sniff
from control_plane.knowledge.schemas import (
    FactSheetOut,
    FactSheetUpdate,
    FaqSource,
    PassageOut,
    SampleSource,
    SearchIn,
    SearchOut,
    SourceOut,
    UrlSource,
)
from control_plane.knowledge.search import search
from control_plane.metering.llm import BudgetExceeded
from control_plane.tenancy.queries import require_scoped
from core.config.settings import get_settings
from core.utils import outbound
from core.utils.clock import system_clock
from core.utils.outbound import UnsafeURL

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/knowledge", tags=["knowledge"])


async def _add(session: AsyncSession, source: KnowledgeSource) -> KnowledgeSource:
    try:
        return await service.add(session, source, now=system_clock.now())
    except service.Refused as exc:
        raise HTTPException(409, str(exc)) from None


@router.get("/sources", response_model=list[SourceOut])
async def list_sources(
    scope: Scope, agent_id: str | None = Query(default=None, max_length=36),
    session: AsyncSession = Depends(get_session),
) -> Any:
    """Newest first. With ``agent_id``: what that agent may use."""
    return await service.list_sources(session, agent_id)


@router.post("/sources/file", response_model=SourceOut, status_code=202)
async def upload_file(
    scope: Scope, file: UploadFile = File(...), agent_id: str | None = Form(default=None, max_length=36),
    session: AsyncSession = Depends(get_session),
) -> Any:
    """PDF, Word, text or Markdown. 413 when it is too large, 409 when there are too many."""
    agent = await service.check_agent(session, agent_id)
    limit = get_settings().knowledge_max_bytes
    data = await file.read(limit + 1)
    if len(data) > limit:
        raise HTTPException(413, f"The file is larger than {limit // (1024 * 1024)} MB.")
    name = (file.filename or "").replace("\x00", "").replace("\\", "/").rpartition("/")[2].strip()[:255]
    try:
        sniff(data, file.content_type or "", name)
    except Unreadable as exc:
        raise HTTPException(415, str(exc)) from None
    return await _add(
        session,
        KnowledgeSource(
            kind="file", title=name or "Document", agent_id=agent, raw=data, size_bytes=len(data),
            content_type=(file.content_type or "")[:128] or None,
        ),
    )


@router.post("/sources/url", response_model=SourceOut, status_code=202)
async def add_url(
    payload: UrlSource, scope: Scope, session: AsyncSession = Depends(get_session)
) -> Any:
    """Read one public page over HTTPS."""
    agent = await service.check_agent(session, payload.agent_id)
    try:
        url = fetch.normalise(payload.url)
        # The job checks again, as the answer may be another by then. Asked here so
        # that the owner hears of a typing error at once.
        await outbound.resolve_public(httpx.URL(url))
    except UnsafeURL as exc:
        raise HTTPException(422, str(exc)) from None
    return await _add(
        session, KnowledgeSource(kind="url", title=payload.title or url[:255], url=url, agent_id=agent)
    )


@router.post("/sources/faq", response_model=SourceOut, status_code=202)
async def add_faq(
    payload: FaqSource, scope: Scope, session: AsyncSession = Depends(get_session)
) -> Any:
    agent = await service.check_agent(session, payload.agent_id)
    try:
        return await service.add_faq(
            session, title=payload.title, items=payload.items, agent_id=agent, now=system_clock.now()
        )
    except service.Refused as exc:
        raise HTTPException(409, str(exc)) from None


@router.post("/sources/sample", response_model=SourceOut, status_code=202)
async def add_sample(
    payload: SampleSource, scope: Scope, session: AsyncSession = Depends(get_session)
) -> Any:
    """A brochure of a fictional coaching institute, in English and Hindi, to try questions on."""
    agent = await service.check_agent(session, payload.agent_id)
    try:
        return await service.add_sample(session, agent_id=agent, now=system_clock.now())
    except service.Refused as exc:
        raise HTTPException(409, str(exc)) from None


@router.get("/sources/{source_id}", response_model=SourceOut)
async def get_source(source_id: str, scope: Scope, session: AsyncSession = Depends(get_session)) -> Any:
    return await require_scoped(session, KnowledgeSource, source_id)


@router.post("/sources/{source_id}/refresh", response_model=SourceOut, status_code=202)
async def refresh_source(source_id: str, scope: Scope, session: AsyncSession = Depends(get_session)) -> Any:
    """Read a page again, or try a failed source again."""
    source = await require_scoped(session, KnowledgeSource, source_id, for_update=True)
    try:
        return await service.refresh(session, source, now=system_clock.now())
    except service.Refused as exc:
        raise HTTPException(409, str(exc)) from None


@router.delete("/sources/{source_id}", response_model=None, status_code=204)
async def delete_source(
    source_id: str, scope: Scope, session: AsyncSession = Depends(get_session)
) -> None:
    """Agents stop finding it at once. An approved fact sheet keeps what was taken from it."""
    await session.delete(await require_scoped(session, KnowledgeSource, source_id))


@router.post("/search", response_model=SearchOut)
async def try_search(
    payload: SearchIn, scope: Scope, session: AsyncSession = Depends(get_session)
) -> Any:
    """What an agent would find for a question."""
    agent = await service.check_agent(session, payload.agent_id)
    found = await search(payload.query, agent_id=agent, limit=payload.limit)
    return SearchOut(
        grounded=found.grounded,
        passages=[PassageOut(**asdict(passage)) for passage in found.passages],
    )


@router.get("/fact-sheets/{agent_id}", response_model=FactSheetOut)
async def get_fact_sheet(
    agent_id: str, scope: Scope, session: AsyncSession = Depends(get_session)
) -> Any:
    """An empty draft when there is none yet."""
    return await service.fact_sheet(session, agent_id)


@router.put("/fact-sheets/{agent_id}", response_model=FactSheetOut)
async def update_fact_sheet(
    agent_id: str, payload: FactSheetUpdate, scope: Scope,
    session: AsyncSession = Depends(get_session),
) -> Any:
    """Approving an empty text takes the fact sheet out of calls."""
    return await service.save_fact_sheet(
        session, agent_id, payload.draft, approve=payload.approve, now=system_clock.now()
    )


@router.post("/fact-sheets/{agent_id}/draft", response_model=FactSheetOut)
async def draft_fact_sheet(agent_id: str, scope: Scope) -> Any:
    """Let the model write a draft from the sources. Calls go on using the approved text."""
    async with session_scope() as session:
        text, sources, pool = await service.documents(session, agent_id)
    try:
        draft = await service.write_draft(text, pool)
    except service.Refused as exc:
        raise HTTPException(409, str(exc)) from None
    except BudgetExceeded:
        raise HTTPException(429, "Today's budget for drafts is used up. Try again tomorrow.") from None
    except Exception as exc:  # noqa: BLE001 - the message could quote the provider
        logger.warning("no fact sheet draft: %s", type(exc).__name__)
        raise HTTPException(502, "The draft could not be written right now. Try again in a minute.") from None
    async with session_scope() as session:
        return await service.store_draft(session, agent_id, draft, sources)
