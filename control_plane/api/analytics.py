"""Analytics endpoints."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import Scope
from control_plane.db.session import get_session
from control_plane.services import analytics as service
from control_plane.services.monitor import hub

router = APIRouter(prefix="/analytics", tags=["analytics"])


@router.get("/overview")
async def overview(
    scope: Scope,
    days: int = Query(default=7, ge=1, le=365),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    data = await service.overview(session, days=days)
    data["live_calls"] = hub.active_count(scope.workspace_id)
    return data


@router.get("/timeseries")
async def timeseries(
    days: int = Query(default=14, ge=1, le=365),
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, Any]]:
    return await service.timeseries(session, days=days)


@router.get("/breakdown")
async def breakdown(
    days: int = Query(default=30, ge=1, le=365),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Everything the analytics page needs in one round trip."""
    return {
        "outcomes": await service.by_outcome(session, days=days),
        "sentiment": await service.by_sentiment(session, days=days),
        "languages": await service.by_language(session, days=days),
        "agents": await service.by_agent(session, days=days),
        "providers": await service.provider_usage(session, days=days),
    }


@router.get("/latency")
async def latency(
    days: int = Query(default=7, ge=1, le=90),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Per-stage latency, so a regression can be attributed to a provider."""
    return await service.latency_breakdown(session, days=days)


@router.get("/failures")
async def failures(
    limit: int = Query(default=20, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, Any]]:
    return await service.recent_failures(session, limit=limit)
