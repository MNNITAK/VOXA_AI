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
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any

import anyio
from fastapi import APIRouter, HTTPException, Query, WebSocket, status
from pydantic import BaseModel
from sqlalchemy import select

from control_plane.api.deps import Scope
from control_plane.db.models import User, Workspace
from control_plane.db.session import session_scope
from control_plane.security.tickets import TICKET_TTL_S, Ticket, tickets
from control_plane.services.monitor import hub
from control_plane.tenancy import system_scope

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/monitor", tags=["monitor"])

#: Mounted without the sign-in dependency: the ticket is the credential.
stream_router = APIRouter(prefix="/monitor", tags=["monitor"])

#: Heartbeat interval for the dashboard stream. Without it, idle connections
#: are silently dropped by proxies and the UI appears frozen.
#: Each one also re-checks that the account may still watch, so disabling a user
#: or suspending a workspace closes its streams within this long.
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


async def _may_watch(ticket: Ticket) -> bool:
    """Whether the account behind a ticket is still active."""
    # The socket has no signed-in user to take a scope from. This reads two flags.
    with system_scope("monitor.ticket"):
        async with session_scope() as session:
            workspace = (
                await session.execute(
                    select(Workspace.is_active).where(Workspace.id == ticket.workspace_id)
                )
            ).scalar_one_or_none()
            if ticket.user_id is None:  # a workspace key, or local development
                return workspace is not False
            user = (
                await session.execute(select(User.is_active).where(User.id == ticket.user_id))
            ).scalar_one_or_none()
    return bool(workspace and user)


@stream_router.websocket("/stream")
async def stream(websocket: WebSocket, ticket: str | None = Query(default=None)) -> None:
    """Control plane → dashboard. Streams the live events of one workspace.

    The ticket decides which. An admin's is their own, like everyone's.
    """
    granted = tickets.consume(ticket)
    if granted is None or not await _may_watch(granted):
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        return

    await websocket.accept()
    queue = await hub.subscribe(granted.workspace_id)

    async def forward() -> None:
        while True:
            await websocket.send_json(await queue.get())

    async def watch() -> None:
        """Ends the stream once the account has lost its access.

        One failed check is tolerated. After two in a row nobody knows whether
        it still has access, so the stream ends and the browser reconnects.
        """
        failed = False
        while True:
            await asyncio.sleep(PING_INTERVAL_S)
            try:
                allowed = await _may_watch(granted)
            except Exception:
                logger.warning("could not check a monitor stream's account", exc_info=True)
                if failed:
                    raise
                failed = True
                continue
            failed = False
            if not allowed:
                await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
                return
            await websocket.send_json({"type": "ping"})

    async def hung_up() -> None:
        while (await websocket.receive())["type"] != "websocket.disconnect":
            pass

    async def until_first(work: Callable[[], Awaitable[None]]) -> None:
        try:
            await work()
        except Exception:  # noqa: BLE001 - usually a send to a browser that has gone
            logger.debug("monitor stream closed", exc_info=True)
            # Returning without a close leaves the other side waiting.
            with contextlib.suppress(Exception):
                await websocket.close(code=status.WS_1011_INTERNAL_ERROR)
        group.cancel_scope.cancel()

    try:
        async with anyio.create_task_group() as group:
            for work in (forward, watch, hung_up):
                group.start_soon(until_first, work)
    finally:
        await hub.unsubscribe(queue)
