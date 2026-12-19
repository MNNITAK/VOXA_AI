"""Worker → control plane API, mounted at ``/internal/v1`` (ARCHITECTURE §2.1 S3, S4).

Never reachable from the internet (Caddy answers 404 for ``/internal/*``) and
closed without ``SERVICE_TOKEN``. Routes about one call also need the token
minted when that call was dispatched, so a worker can only touch the call it is
running.

LiveKit carries nothing but ``{call_id, call_token}``; the configuration, the
caller's details and the provider keys are fetched from here.
"""

from __future__ import annotations

import contextlib
import json
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Response, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import WorkerCall, require_service_token
from control_plane.api.schemas import InboundResolveRequest
from control_plane.db.models import Call
from control_plane.db.session import get_session, session_scope
from control_plane.security.calltoken import call_token_matches
from control_plane.services import calls as call_service
from control_plane.services import credentials as credential_service
from control_plane.services import vad as vad_service
from control_plane.services.inbound import InboundRejected, resolve_inbound
from control_plane.services.monitor import hub
from control_plane.tenancy import require_tenant_scope, system_scope, with_scope
from control_plane.tenancy.queries import locate
from core.briefs.plan import CallPlan

logger = logging.getLogger(__name__)

router = APIRouter(tags=["internal"])


class WorkerCredentials(BaseModel):
    #: Provider id → key, in plain text.
    credentials: dict[str, str]


class InboundAssignment(BaseModel):
    """Who answers an inbound call, with the plan inline to save a round trip."""

    call_id: str
    call_token: str
    plan: CallPlan


@router.get("/credentials", response_model=WorkerCredentials)
async def worker_credentials(
    response: Response, session: AsyncSession = Depends(get_session)
) -> WorkerCredentials:
    """Every active provider key. The one place they leave this process."""
    response.headers["Cache-Control"] = "no-store"
    resolver = await credential_service.load_resolver(session)
    return WorkerCredentials(credentials=resolver.as_dict())


@router.get("/calls/{call_id}/plan", response_model=CallPlan)
async def call_plan(call: WorkerCall) -> dict[str, Any]:
    """Everything the worker needs to run this call."""
    if call.ended_at is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "this call has already ended")
    plan = (call.call_metadata or {}).get("plan")
    if not plan:
        raise HTTPException(status.HTTP_409_CONFLICT, "this call has no plan")
    return plan


@router.post("/calls/{call_id}/ended", status_code=status.HTTP_202_ACCEPTED)
async def call_ended(call: WorkerCall, result: dict[str, Any]) -> dict[str, str]:
    """Final result, for a worker whose monitor socket is down."""
    await _record_end(call.id, result)
    return {"status": "accepted"}


@router.post("/calls/{call_id}/vad/chunks", status_code=status.HTTP_202_ACCEPTED)
async def ingest_vad_chunks(
    call: WorkerCall,
    payload: dict[str, Any],
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Accepts a batch of compressed trace chunks.

    202 rather than 201: the worker is not waiting on the rollup, and must
    never be. Duplicate sequence numbers are ignored, so a retry after a
    timeout is safe.
    """
    chunks = payload.get("chunks") or []
    row = await vad_service.ingest_chunks(
        session,
        call.id,
        header=payload.get("header") or {},
        chunks=chunks,
        workspace_id=call.workspace_id,
    )
    return {"call_id": call.id, "stored": len(chunks), "frames": row.frame_count}


@router.post("/numbers/inbound/resolve", response_model=InboundAssignment)
async def resolve_inbound_call(
    payload: InboundResolveRequest, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """Tell the worker who answers this call. Called once, per inbound call.

    A 409 here means "hang up" - the worker must not fall back to a default
    agent, because answering an unassigned number with someone else's agent is
    a data-leak between customers, not a graceful degradation.
    """
    try:
        assignment = await resolve_inbound(
            session,
            dialled=payload.dialled,
            caller=payload.caller,
            room_name=payload.room_name,
            sip_call_id=payload.sip_call_id,
        )
    except InboundRejected as exc:
        logger.warning("inbound rejected for %s: %s", payload.dialled, exc)
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    # The worker uses the call token as soon as it has this response, which can
    # be before the session dependency commits.
    await session.commit()
    return assignment


# --------------------------------------------------------------------------- #
#  Live monitor ingest
# --------------------------------------------------------------------------- #

#: Mounted without router-level auth: a dependency that raises cannot close a
#: WebSocket cleanly, so the handler checks the token itself.
ingest_router = APIRouter(tags=["internal"])


@ingest_router.websocket("/monitor/ingest")
async def ingest(websocket: WebSocket) -> None:
    """Accepts events, snapshots and final results from a worker."""
    try:
        await require_service_token(websocket.headers.get("x-service-token"))
    except HTTPException:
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

    if kind == "call_ended":
        # Live events are ephemeral; this one writes the durable record, so it
        # has to prove it comes from the worker running this call.
        call = await _find_call(call_id)
        token_hash = call.call_token_hash if call else None
        if not call_token_matches(message.get("call_token"), token_hash):
            logger.warning("call_ended for %s refused: bad call token", call_id)
            return
        with with_scope(call.workspace_id):
            await _record_end(call_id, message.get("result") or {})
        return

    # Whose call this is comes from its row, never from the message: it decides
    # which dashboards see the transcript.
    workspace_id = hub.workspace_of(call_id)
    if workspace_id is None:
        call = await _find_call(call_id)
        if call is None:
            logger.warning("dropped a %s for unknown call %s", kind, call_id)
            return
        workspace_id = call.workspace_id

    if kind == "event":
        await hub.publish_event(call_id, message.get("event") or {}, workspace_id=workspace_id)
    elif kind == "snapshot":
        await hub.publish_snapshot(
            call_id, message.get("snapshot") or {}, workspace_id=workspace_id
        )
    elif kind == "vad":
        await hub.publish_vad(call_id, message.get("vad") or {}, workspace_id=workspace_id)


async def _find_call(call_id: str) -> Call | None:
    with system_scope("monitor.ingest"):
        async with session_scope() as session:
            return await locate(session, Call, call_id)


async def _record_end(call_id: str, result: dict[str, Any]) -> None:
    """Persist the durable record, then drop the live entry. Needs the call's scope.

    A DB failure here must not leave a ghost call pinned in the monitor.
    """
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
        await hub.end_call(
            call_id, result.get("metrics"), workspace_id=require_tenant_scope().workspace_id
        )
