"""VAD trace ingest and analysis.

Mounted under ``/calls`` so the debugger's URLs read as properties of a call
rather than a parallel system: ``/calls/{id}/vad``, ``/calls/{id}/vad/series``.

The read endpoints are resolution-aware. The client says which window it is
looking at and how many points it can draw; the server decides whether that
warrants raw 20 ms frames or buckets. A twenty-minute call is 60,000 frames
and no chart is 60,000 pixels wide.
"""

from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Call
from control_plane.db.session import get_session
from control_plane.services import vad as service

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/calls", tags=["vad"])


async def _require_call(session: AsyncSession, call_id: str) -> Call:
    call = await session.get(Call, call_id)
    if call is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"call {call_id} not found")
    return call


@router.post("/{call_id}/vad/chunks", status_code=status.HTTP_202_ACCEPTED)
async def ingest(
    call_id: str,
    payload: dict[str, Any],
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Worker → control plane. Accepts a batch of compressed trace chunks.

    202 rather than 201: the worker is not waiting on the rollup, and must
    never be. Duplicate sequence numbers are ignored, so a retry after a
    timeout is safe.
    """
    call = await session.get(Call, call_id)
    if call is None:
        # Chunks can outrun the call row on a fast failure. Dropping them is
        # correct - a trace with no call is unreachable in the UI anyway - and
        # must not look like a worker error.
        logger.debug("vad chunks for unknown call %s, dropped", call_id)
        return {"call_id": call_id, "stored": 0, "status": "unknown_call"}

    chunks = payload.get("chunks") or []
    row = await service.ingest_chunks(
        session,
        call_id,
        header=payload.get("header") or {},
        chunks=chunks,
        workspace_id=call.workspace_id,
    )
    return {"call_id": call_id, "stored": len(chunks), "frames": row.frame_count}


@router.get("/{call_id}/vad")
async def overview(
    call_id: str, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """Header for the debugger: configuration, rollup and issue list."""
    await _require_call(session, call_id)
    row = await service.get_session_row(session, call_id)
    if row is None:
        return {"call_id": call_id, "available": False}

    return {
        "call_id": call_id,
        "available": row.frame_count > 0,
        "agent_id": row.agent_id,
        "format_version": row.format_version,
        "algorithm": row.algorithm,
        "config_version": row.config_version,
        "config": row.config,
        "frame_ms": row.frame_ms,
        "frame_count": row.frame_count,
        "started_epoch": row.started_epoch,
        # Surfaced rather than hidden: a hole in the timeline changes how the
        # charts should be read, and the UI says so.
        "dropped_chunks": row.dropped_chunks,
        "summary": row.summary,
        "issues": row.issues,
    }


@router.get("/{call_id}/vad/series")
async def series(
    call_id: str,
    from_ms: float | None = Query(None, ge=0),
    to_ms: float | None = Query(None, ge=0),
    max_points: int = Query(1_200, ge=50, le=service.MAX_POINTS),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Chart data for a window, bucketed to fit ``max_points``.

    Zoom in far enough and the window contains fewer frames than the point
    budget, at which point this returns raw 20 ms frames and ``bucketed`` goes
    false — the same endpoint serves both ends of the zoom range.
    """
    await _require_call(session, call_id)
    row = await service.get_session_row(session, call_id)
    config = dict(row.config) if row else {}

    frames = await service.load_frames(
        session, call_id, config=config, from_ms=from_ms, to_ms=to_ms
    )
    data = service.downsample(frames, max_points=max_points)
    return {
        "call_id": call_id,
        "from_ms": from_ms,
        "to_ms": to_ms,
        "frame_ms": row.frame_ms if row else 20.0,
        "config": config,
        **data,
    }


@router.get("/{call_id}/vad/frames")
async def frames(
    call_id: str,
    from_ms: float = Query(..., ge=0),
    to_ms: float = Query(..., ge=0),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Raw, un-aggregated frames for a bounded window.

    Window-bounded and capped on purpose: this is what the inspector calls
    when someone clicks a point, not a bulk export.
    """
    await _require_call(session, call_id)
    if to_ms < from_ms:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "to_ms must be >= from_ms")

    row = await service.get_session_row(session, call_id)
    config = dict(row.config) if row else {}
    window = await service.load_frames(
        session, call_id, config=config, from_ms=from_ms, to_ms=to_ms
    )
    if len(window) > service.MAX_POINTS:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"window holds {len(window)} frames, over the {service.MAX_POINTS} cap - "
            "narrow the range or use /vad/series",
        )
    return {
        "call_id": call_id,
        "from_ms": from_ms,
        "to_ms": to_ms,
        "config": config,
        "frames": [f.to_dict() for f in window],
    }


@router.get("/{call_id}/vad/segments")
async def segments(
    call_id: str, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """Speech runs, for the state band and for jumping between utterances."""
    await _require_call(session, call_id)
    row = await service.get_session_row(session, call_id)
    config = dict(row.config) if row else {}
    all_frames = await service.load_frames(session, call_id, config=config)
    return {
        "call_id": call_id,
        "segments": service.speech_segments(
            all_frames, frame_ms=row.frame_ms if row else 20.0
        ),
    }


@router.delete("/{call_id}/vad", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def purge(call_id: str, session: AsyncSession = Depends(get_session)) -> None:
    """Drop a call's trace. The manual half of a retention policy."""
    await service.purge(session, call_id)
