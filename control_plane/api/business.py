"""The owner's home page, analytics and daily summary (§11.2 B5)."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import Scope
from control_plane.business import digest, queries
from control_plane.business.schemas import AnalyticsOut, DigestIn, DigestOut, HomeOut
from control_plane.connectors.adapters.voxa_business import TITLE as CALLBACK_TITLE
from control_plane.db.models import Task
from control_plane.db.session import get_session
from control_plane.tenancy.queries import NotFound, require_scoped
from core.utils.clock import system_clock

router = APIRouter(prefix="/business", tags=["business"])


@router.get("/home", response_model=HomeOut)
async def home(scope: Scope, session: AsyncSession = Depends(get_session)) -> Any:
    """Today's calls, and the people to get back to."""
    return await queries.home(session, now=system_clock.now())


@router.get("/analytics", response_model=AnalyticsOut)
async def analytics(
    scope: Scope,
    days: int = Query(default=30, ge=1, le=365),
    demo: bool = Query(default=False, description="Self-demos instead of real calls"),
    session: AsyncSession = Depends(get_session),
) -> Any:
    """Phone calls with customers, by the days of the owner's calendar."""
    return await queries.analytics(session, now=system_clock.now(), days=days, demo=demo)


@router.post("/callbacks/{task_id}/done", response_model=None, status_code=204)
async def callback_done(task_id: str, scope: Scope, session: AsyncSession = Depends(get_session)) -> None:
    """Somebody has called them back."""
    task = await require_scoped(session, Task, task_id, for_update=True)
    if task.call_id is None or not task.title.startswith(CALLBACK_TITLE):
        raise NotFound(f"call back {task_id} not found")
    if task.status == "open":
        task.status, task.completed_at = "done", system_clock.now()


@router.get("/digest", response_model=DigestOut)
async def get_digest(scope: Scope, session: AsyncSession = Depends(get_session)) -> Any:
    """Whether the daily summary is sent, and where to."""
    return await digest.setting(session)


@router.put("/digest", response_model=DigestOut)
async def set_digest(payload: DigestIn, scope: Scope, session: AsyncSession = Depends(get_session)) -> Any:
    await digest.change(session, payload)
    return await digest.setting(session)
