"""Live call monitoring, dashboard side.

Reads from :class:`MonitorHub`, which the worker feeds through
``/internal/v1/monitor/ingest`` (``api/internal.py``). The two sides live in
different routers with different credentials, so a dashboard client can never
inject fake call state.

The HTTP routes authenticate like every other dashboard route. The WebSocket
cannot - browsers do not let a page set headers on the handshake - so it takes a
single-use ticket from ``POST /monitor/tickets`` instead.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Query, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel

from control_plane.api.deps import Scope
from control_plane.security.tickets import TICKET_TTL_S, tickets
from control_plane.services.monitor import hub

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/monitor", tags=["monitor"])

#: Mounted without the sign-in dependency: the ticket is the credential.
stream_router = APIRouter(prefix="/monitor", tags=["monitor"])

#: Heartbeat interval for the dashboard stream. Without it, idle connections
#: are silently dropped by proxies and the UI appears frozen.
PING_INTERVAL_S = 20.0


class MonitorTicket(BaseModel):
    #: Pass as ``?ticket=`` to ``/api/v1/monitor/stream``. Works once.
    ticket: str
    expires_in: int


@router.get("/active")
async def active_calls(scope: Scope) -> dict[str, Any]:
    """Snapshot of the workspace's calls currently in progress."""
    calls = hub.active_calls(scope.workspace_id)
    return {"calls": calls, "count": len(calls)}


@router.get("/active/{call_id}")
async def active_call(call_id: str, scope: Scope) -> dict[str, Any]:
    payload = hub.get(call_id, scope.workspace_id)
    if payload is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"call {call_id} is not live")
    return payload


@router.post("/tickets", response_model=MonitorTicket, status_code=status.HTTP_201_CREATED)
async def create_ticket(scope: Scope) -> MonitorTicket:
    """Issue a ticket for one connection to the live stream."""
    ticket = tickets.issue(
        scope.workspace_id,
        user_id=scope.user_id,
        is_platform_admin=scope.is_platform_admin,
    )
    return MonitorTicket(ticket=ticket, expires_in=int(TICKET_TTL_S))


@stream_router.websocket("/stream")
async def stream(websocket: WebSocket, ticket: str | None = Query(default=None)) -> None:
    """Control plane → dashboard. Streams the live events of one workspace.

    The ticket decides which. An admin's is their own, like everyone's.
    """
    granted = tickets.consume(ticket)
    if granted is None:
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept()
    queue = await hub.subscribe(granted.workspace_id)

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
