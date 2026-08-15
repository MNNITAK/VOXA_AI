"""Live call monitoring: worker ingest and dashboard streaming.

Two WebSocket endpoints on opposite sides of :class:`MonitorHub`:

* ``/monitor/ingest`` - workers push events and periodic snapshots here.
* ``/monitor/stream`` - dashboards subscribe here and receive the fan-out.

Keeping them separate means a dashboard client can never inject fake call state,
and worker connections can be authenticated differently from browser sessions.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, WebSocket, WebSocketDisconnect, status
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.session import get_session, session_scope
from control_plane.services import calls as call_service
from control_plane.services.monitor import hub
from core.config.settings import get_settings

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/monitor", tags=["monitor"])

#: Heartbeat interval for the dashboard stream. Without it, idle connections
#: are silently dropped by proxies and the UI appears frozen.
PING_INTERVAL_S = 20.0


@router.get("/active")
async def active_calls() -> dict[str, Any]:
    """Snapshot of every call currently in progress."""
    return {"calls": hub.active_calls(), "count": hub.active_count}


@router.get("/active/{call_id}")
async def active_call(call_id: str) -> dict[str, Any]:
    payload = hub.get(call_id)
    if payload is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"call {call_id} is not live")
    return payload


@router.websocket("/ingest")
async def ingest(websocket: WebSocket) -> None:
    """Worker → control plane. Accepts events, snapshots and final results."""
    expected = get_settings().api_key
    supplied = websocket.query_params.get("api_key")
    if expected and supplied != expected:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept()
    logger.info("worker connected to monitor ingest")

    try:
        while True:
            raw = await websocket.receive_text()
            try:
                message = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning("worker sent malformed JSON")
                continue

            await _handle_ingest(message)

    except WebSocketDisconnect:
        logger.info("worker disconnected from monitor ingest")
    except Exception:  # noqa: BLE001
        logger.exception("monitor ingest failed")
        with contextlib.suppress(Exception):
            await websocket.close()


async def _handle_ingest(message: dict[str, Any]) -> None:
    kind = message.get("type")
    call_id = message.get("call_id")
    if not call_id:
        return

    if kind == "event":
        await hub.publish_event(call_id, message.get("event") or {})

    elif kind == "snapshot":
        await hub.publish_snapshot(call_id, message.get("snapshot") or {})

    elif kind == "vad":
        await hub.publish_vad(call_id, message.get("vad") or {})

    elif kind == "call_ended":
        # Persist the durable record, then drop the live entry. A DB failure
        # here must not leave a ghost call pinned in the monitor.
        result = message.get("result") or {}
        try:
            async with session_scope() as session:
                await call_service.finalise(
                    session,
                    call_id,
                    status=result.get("status", "completed"),
                    transcript=result.get("transcript"),
                    events=result.get("events"),
                    metrics=result.get("metrics"),
                    summary=result.get("summary"),
                    outcome=result.get("outcome"),
                    sentiment=result.get("sentiment"),
                    extracted=result.get("extracted"),
                    error=result.get("error"),
                    recording_path=result.get("recording_path"),
                    language=result.get("language"),
                )
        except Exception:  # noqa: BLE001
            logger.exception("failed to persist call %s", call_id)
        finally:
            await hub.end_call(call_id, result.get("metrics"))


@router.websocket("/stream")
async def stream(websocket: WebSocket) -> None:
    """Control plane → dashboard. Streams every live call event."""
    expected = get_settings().api_key
    supplied = websocket.query_params.get("api_key")
    if expected and supplied != expected:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept()
    queue = await hub.subscribe()

    async def heartbeat() -> None:
        while True:
            await asyncio.sleep(PING_INTERVAL_S)
            await websocket.send_json({"type": "ping"})

    pinger = asyncio.create_task(heartbeat())

    try:
        while True:
            message = await queue.get()
            await websocket.send_json(message)
    except WebSocketDisconnect:
        pass
    except Exception:  # noqa: BLE001
        logger.debug("monitor stream closed", exc_info=True)
    finally:
        pinger.cancel()
        await asyncio.gather(pinger, return_exceptions=True)
        await hub.unsubscribe(queue)


@router.post("/ingest/event")
async def ingest_event_http(
    payload: dict[str, Any], session: AsyncSession = Depends(get_session)
) -> dict[str, str]:
    """HTTP fallback for workers that cannot hold a WebSocket open.

    Same semantics as the socket, one event per request. Useful behind proxies
    or serverless runtimes that terminate long-lived connections.
    """
    await _handle_ingest(payload)
    return {"status": "accepted"}
