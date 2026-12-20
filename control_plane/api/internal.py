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
import math
from datetime import datetime, timezone
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Response, WebSocket, WebSocketDisconnect, status
from pydantic import BaseModel, Field
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import WorkerCall, require_service_token
from control_plane.api.schemas import InboundResolveRequest
from control_plane.briefs import lifecycle
from control_plane.compliance import suppression
from control_plane.db.models import Call
from control_plane.db.session import get_session, session_scope
from control_plane.security.calltoken import call_token_matches
from control_plane.services import credentials as credential_service
from control_plane.services import selftest
from control_plane.services import vad as vad_service
from control_plane.services.inbound import InboundRejected, resolve_inbound
from control_plane.services.monitor import hub
from control_plane.tenancy import require_tenant_scope, system_scope, with_scope
from control_plane.tenancy.queries import locate, require_scoped
from control_plane.verification import service as verification
from core.briefs.outcome import call_status_for_disconnect
from core.briefs.plan import CallPlan
from core.briefs.script import STOP_KEY
from core.config.enums import CallStatus, FinalSource
from core.utils.clock import system_clock
from core.utils.jsonsafe import json_safe

logger = logging.getLogger(__name__)

router = APIRouter(tags=["internal"])


class WorkerCredentials(BaseModel):
    #: Provider id → key, in plain text.
    credentials: dict[str, str]
    #: Provider id → what belongs to the key and is no secret, e.g. Azure's endpoint.
    options: dict[str, dict[str, Any]] = {}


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
    return WorkerCredentials(credentials=resolver.as_dict(), options=resolver.shared_options())


@router.get("/calls/{call_id}/plan", response_model=CallPlan)
async def call_plan(call: WorkerCall) -> dict[str, Any]:
    """Everything the worker needs to run this call.

    **409** means the call is over: leave the room and report nothing. **404**
    means it has no plan: it cannot run, and its record should say so.
    """
    if call.ended_at is not None or call.status == CallStatus.CANCELED:
        raise HTTPException(status.HTTP_409_CONFLICT, "this call has already ended")
    plan = (call.call_metadata or {}).get("plan")
    if not plan:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "this call has no plan")
    return plan


class CallStarted(BaseModel):
    """The callee picked up."""

    #: Epoch seconds. Now, when absent.
    answered_at: float | None = None


class CallNotAnswered(BaseModel):
    """The line closed, or 45 s passed, without an answer."""

    #: LiveKit's disconnect reason (``USER_REJECTED``, ``USER_UNAVAILABLE``, ...)
    #: or ``timeout``.
    reason: str = Field(default="", max_length=64)
    error: str | None = Field(default=None, max_length=2000)
    ended_at: float | None = None
    #: The worker saw the phone ring.
    rang: bool = False


class Acknowledged(BaseModel):
    """The report is stored. ``duplicate``: it had been before, nothing changed."""

    status: Literal["recorded", "duplicate"]


@router.post("/calls/{call_id}/started", response_model=Acknowledged)
async def call_started(call: WorkerCall, report: CallStarted) -> dict[str, str]:
    """The dialer usually knows already. This covers a dialer that died while it rang."""
    at = _when(report.answered_at) or datetime.now(timezone.utc)
    async with session_scope() as session:
        await lifecycle.mark_answered(session, call.id, at=at)
        await session.execute(
            update(Call).where(Call.id == call.id).values(last_heartbeat_at=datetime.now(timezone.utc))
        )
    return {"status": "recorded"}


@router.post("/calls/{call_id}/heartbeat", response_model=Acknowledged)
async def call_heartbeat(call: WorkerCall) -> dict[str, str]:
    """Sent every 30 s. Without one for 90 s, and no room, the call is ``worker_lost``."""
    async with session_scope() as session:
        await session.execute(
            update(Call).where(Call.id == call.id).values(last_heartbeat_at=datetime.now(timezone.utc))
        )
    return {"status": "recorded"}


@router.post("/calls/{call_id}/not-answered", response_model=Acknowledged)
async def call_not_answered(call: WorkerCall, report: CallNotAnswered) -> dict[str, str]:
    """Nobody picked up. The dialer's SIP code, if it has one, decides why."""
    outcome = call_status_for_disconnect(report.reason)
    return await _record_end(
        call.id,
        {
            "status": outcome,
            "ended_reason": outcome,
            "error": report.error,
            "ended_at": report.ended_at,
            "rang": report.rang,
        },
    )


@router.post("/calls/{call_id}/ended", response_model=Acknowledged)
async def call_ended(call: WorkerCall, result: dict[str, Any]) -> dict[str, str]:
    """The final record of a call.

    Answers 200 only once it is committed. On anything else the worker keeps the
    report and sends it again, which is harmless.
    """
    return await _record_end(call.id, result)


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
        await session.commit()
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    # The worker uses the call token as soon as it has this response, which can
    # be before the session dependency commits.
    await session.commit()
    return assignment


class Heartbeat(BaseModel):
    #: Whether the worker is registered with LiveKit; null when it cannot tell.
    registered: bool | None = None


@router.post("/worker/heartbeat", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def worker_heartbeat(payload: Heartbeat, session: AsyncSession = Depends(get_session)) -> None:
    """Sent every 15 s by each worker's main process. The number self-test reads it."""
    await selftest.record_heartbeat(session, registered=payload.registered, now=system_clock.now())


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
        # Workers now post this to /calls/{id}/ended, which is acknowledged; an
        # older one still sends it here and cannot be told that it failed.
        with with_scope(call.workspace_id):
            try:
                await _record_end(call_id, message.get("result") or {})
            except Exception:  # noqa: BLE001 - keep the socket for the live events
                logger.exception("failed to persist call %s", call_id)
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


#: What a worker may put in its report, and the type it has to have.
_REPORT_FIELDS: dict[str, type] = {
    "rang": bool,
    "transcript": list,
    "events": list,
    "metrics": dict,
    "summary": str,
    "outcome": str,
    "sentiment": str,
    "extracted": dict,
    "error": str,
    "recording_path": str,
    "language": str,
    "ended_reason": str,
}


def _when(epoch: Any) -> datetime | None:
    """Epoch seconds from a worker, or None if it is not a time that has passed."""
    if isinstance(epoch, bool) or not isinstance(epoch, int | float) or not math.isfinite(epoch):
        return None
    now = datetime.now(timezone.utc)
    if not 0 < epoch:
        return None
    return now if epoch >= now.timestamp() else datetime.fromtimestamp(epoch, timezone.utc)


async def _stop_calls(call_id: str) -> None:
    """They pressed the key that a verification call offers to end all calls (§11.1)."""
    now = system_clock.now()
    async with session_scope() as session:
        call = await require_scoped(session, Call, call_id)
        if not call.redacted or call.answered_at is None:
            logger.error("call %s: a key to stop calls that it never offered; ignored", call_id)
            return
        await verification.forget_code(session, call)
    await suppression.opt_out_by_key(call_id, key=STOP_KEY, now=now)


async def _record_end(call_id: str, result: dict[str, Any]) -> dict[str, str]:
    """Commit the durable record, then drop the live entry. Needs the call's scope.

    Raises when it could not be stored, so that the worker sends it again; the
    monitor must not keep showing a ghost call either way.
    """
    result = json_safe(result)
    fields = {}
    for name, kind in _REPORT_FIELDS.items():
        value = result.get(name)
        if isinstance(value, kind):
            fields[name] = value
        elif value is not None:
            # Losing one field beats a report that can never be stored.
            logger.error("call %s: dropped %s of type %s", call_id, name, type(value).__name__)
    try:
        async with session_scope() as session:
            call, _, __ = await lifecycle.lock_call(session, call_id)
            duplicate = call is not None and call.final_source == FinalSource.REPORTED
            await lifecycle.finalise(
                session,
                call_id,
                status=str(result.get("status") or CallStatus.COMPLETED),
                answered_at=_when(result.get("answered_at")),
                ended_at=_when(result.get("ended_at")),
                **fields,
            )
        if result.get("stop_calls") is True:
            await _stop_calls(call_id)
        elif fields.get("transcript"):
            await suppression.settle_transcript(call_id, now=system_clock.now())
    finally:
        await hub.end_call(
            call_id, fields.get("metrics"), workspace_id=require_tenant_scope().workspace_id
        )
    return {"status": "duplicate" if duplicate else "recorded"}
