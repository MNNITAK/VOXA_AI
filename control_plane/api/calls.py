"""Call launcher and history."""

from __future__ import annotations

import csv
import io
import logging
from typing import Any

from fastapi import APIRouter, Depends, File, HTTPException, Query, UploadFile, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import SOURCE_IDENTITY, Scope
from control_plane.api.schemas import (
    BatchCallCreate,
    CallCreate,
    CallDetail,
    CallLaunched,
    CallOut,
    Paginated,
    WebCallCreate,
)
from control_plane.briefs.lifecycle import retryable_calls
from control_plane.briefs.why import explain_call
from control_plane.db.models import Call
from control_plane.db.session import get_session
from control_plane.services import calls as service
from control_plane.services.monitor import hub
from control_plane.services.telephony import TelephonyError
from control_plane.tenancy.queries import NotFound, require_scoped
from core.config.enums import CallDirection
from core.utils.clock import system_clock

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/calls", tags=["calls"])

#: Column names accepted as the phone number in an uploaded CSV.
_PHONE_COLUMNS = ("phone_number", "phone", "number", "mobile", "to", "tel")


@router.post("", response_model=CallLaunched, status_code=status.HTTP_201_CREATED)
async def create_call(
    payload: CallCreate, session: AsyncSession = Depends(get_session)
) -> CallLaunched:
    """Place (or schedule) a single call. ``why`` says what will stop it."""
    try:
        call = await service.launch(
            session,
            agent_id=payload.agent_id,
            phone_number=payload.phone_number,
            variables=payload.variables,
            metadata=payload.metadata,
            overrides=payload.overrides,
            scheduled_at=payload.scheduled_at,
        )
    except (ValueError, TelephonyError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    why = await explain_call(session, call, now=system_clock.now())
    return CallLaunched.model_validate(call).model_copy(update={"why": why})


@router.post("/web", status_code=status.HTTP_201_CREATED)
async def start_web_call(
    payload: WebCallCreate, scope: Scope, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """Provision a browser call and return LiveKit join credentials.

    The agent is *not* in the room yet - the browser must connect and then call
    ``/web/{call_id}/connect``. See ``services.calls.start_web_call`` for why the
    two steps cannot be collapsed into one.
    """
    try:
        return await service.start_web_call(
            session,
            agent_id=payload.agent_id,
            variables=payload.variables,
            metadata=payload.metadata,
            signed_in_user_id=scope.user_id if scope.source == SOURCE_IDENTITY else None,
        )
    except (ValueError, TelephonyError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


@router.post("/web/{call_id}/connect", response_model=CallOut)
async def connect_web_call(
    call_id: str, session: AsyncSession = Depends(get_session)
) -> Call:
    """Bring the agent into a web room the browser has already joined."""
    try:
        return await service.connect_web_call(session, call_id)
    except (ValueError, TelephonyError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


@router.post("/batch")
async def create_batch(
    payload: BatchCallCreate, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """Queue many calls. ``concurrency`` is accepted but the dialer sets the pace."""
    try:
        results = await service.launch_batch(
            session,
            agent_id=payload.agent_id,
            contacts=payload.contacts,
            metadata=payload.metadata,
            overrides=payload.overrides,
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc

    dispatched = sum(1 for r in results if r.get("call_id"))
    return {
        "requested": len(payload.contacts),
        "dispatched": dispatched,
        "failed": len(results) - dispatched,
        "results": results,
    }


@router.post("/upload-csv")
async def upload_csv(file: UploadFile = File(...)) -> dict[str, Any]:
    """Parse a contact CSV into the shape the batch endpoint expects.

    Parsing is separated from dispatch on purpose: the operator sees exactly
    what was understood - and which rows were rejected - before any number is
    dialled.
    """
    if not file.filename or not file.filename.lower().endswith(".csv"):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "please upload a .csv file")

    raw = await file.read()
    if len(raw) > 5 * 1024 * 1024:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "CSV exceeds the 5 MB limit")

    try:
        text = raw.decode("utf-8-sig")  # strip the BOM Excel adds
    except UnicodeDecodeError:
        text = raw.decode("latin-1")

    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "CSV has no header row")

    lookup = {name.strip().lower(): name for name in reader.fieldnames}
    phone_column = next((lookup[c] for c in _PHONE_COLUMNS if c in lookup), None)
    if phone_column is None:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"no phone column found. Expected one of: {', '.join(_PHONE_COLUMNS)}. "
            f"Found: {', '.join(reader.fieldnames)}",
        )

    contacts: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []

    for index, row in enumerate(reader, start=2):  # row 1 is the header
        number = (row.get(phone_column) or "").strip()
        if not number:
            rejected.append({"row": index, "reason": "missing phone number"})
            continue

        variables = {
            key.strip(): (value or "").strip()
            for key, value in row.items()
            if key and key != phone_column and (value or "").strip()
        }
        contacts.append({"phone_number": number, "variables": variables})

    return {
        "filename": file.filename,
        "detected_phone_column": phone_column,
        "variable_columns": [c for c in reader.fieldnames if c != phone_column],
        "contacts": contacts,
        "accepted": len(contacts),
        "rejected": rejected,
    }


@router.get("", response_model=Paginated)
async def list_calls(
    agent_id: str | None = None,
    campaign_id: str | None = None,
    call_status: str | None = Query(default=None, alias="status"),
    search: str | None = None,
    limit: int = Query(default=50, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    session: AsyncSession = Depends(get_session),
) -> Paginated:
    query = select(Call)
    count_query = select(func.count(Call.id))

    for condition in (
        (Call.agent_id == agent_id) if agent_id else None,
        (Call.campaign_id == campaign_id) if campaign_id else None,
        (Call.status == call_status) if call_status else None,
        (Call.phone_number.ilike(f"%{search}%")) if search else None,
    ):
        if condition is not None:
            query = query.where(condition)
            count_query = count_query.where(condition)

    total = (await session.execute(count_query)).scalar_one()
    rows = (
        await session.execute(
            query.order_by(Call.created_at.desc()).limit(limit).offset(offset)
        )
    ).scalars().all()

    return Paginated(
        items=[CallOut.model_validate(row).model_dump(mode="json") for row in rows],
        total=int(total),
        limit=limit,
        offset=offset,
    )


@router.get("/{call_id}", response_model=CallDetail)
async def get_call(call_id: str, session: AsyncSession = Depends(get_session)) -> CallDetail:
    call = await require_scoped(session, Call, call_id)
    why = await explain_call(session, call, now=system_clock.now())
    return CallDetail.model_validate(call).model_copy(update={"why": why})


@router.post("/{call_id}/retry", response_model=CallOut, status_code=status.HTTP_201_CREATED)
async def retry_call(call_id: str, session: AsyncSession = Depends(get_session)) -> Call:
    try:
        return await service.retry_failed(session, call_id)
    except (ValueError, TelephonyError) as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


@router.post("/{call_id}/hangup", status_code=status.HTTP_202_ACCEPTED)
async def hangup_call(
    call_id: str, session: AsyncSession = Depends(get_session)
) -> dict[str, str]:
    """End a live call from the monitoring view."""
    try:
        call = await service.hang_up(session, call_id)
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    await hub.end_call(call_id, {"reason": "operator_hangup"}, workspace_id=call.workspace_id)
    return {"call_id": call_id, "status": "hangup_requested"}


@router.post("/retry-failed")
async def retry_all_failed(
    agent_id: str | None = None,
    limit: int = Query(default=25, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """Bulk-retry recent failures - the 'Retry Failed Calls' launcher action.

    Leaves out calls that were answered, refused by the gate, or may have rung
    without anybody knowing, and calls that were retried before: running this
    twice calls nobody twice.
    """
    query = select(Call).where(
        *retryable_calls(), Call.direction == CallDirection.OUTBOUND, Call.redacted.is_(False)
    )
    if agent_id:
        query = query.where(Call.agent_id == agent_id)

    rows = (
        await session.execute(query.order_by(Call.created_at.desc()).limit(limit))
    ).scalars().all()

    results: list[dict[str, Any]] = []
    for original in rows:
        try:
            if (await service.latest_retry(session, original.id))[0]:
                results.append({"original_call_id": original.id, "error": "already retried"})
                continue
            retry = await service.retry_failed(
                session, original.id, priority=service.PRIORITY_BULK
            )
            results.append(
                {"original_call_id": original.id, "new_call_id": retry.id, "status": retry.status}
            )
        except (NotFound, ValueError, TelephonyError) as exc:
            results.append({"original_call_id": original.id, "error": str(exc)})

    retried = sum("new_call_id" in r for r in results)
    return {"eligible": len(rows), "retried": retried, "results": results}
