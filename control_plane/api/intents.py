"""Scheduled intent calls (ARCHITECTURE §11.2 B6, §12): lists of people to call, each for their own reason.

No route here dials. An entry is a call brief, so single ones are also cancelled,
run now and repeated with ``/briefs/{id}/cancel``, ``/run-now`` and ``/rerun``.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Response, UploadFile, status
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import Scope
from control_plane.briefs import intents, intents_csv, service
from control_plane.db.session import get_session

Session = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(prefix="/intent-batches", tags=["intent calls"])


def _refused(exc: Exception) -> HTTPException:
    if isinstance(exc, ValidationError):
        return HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, intents.first_error(exc))
    code = status.HTTP_409_CONFLICT if isinstance(exc, service.Conflict) else status.HTTP_400_BAD_REQUEST
    return HTTPException(code, str(exc))


@router.get("", response_model=intents.BatchPage)
async def list_batches(
    session: Session, limit: int = Query(25, ge=1, le=100), offset: int = Query(0, ge=0)
) -> Any:
    return await intents.page(session, limit=limit, offset=offset)


@router.post("", response_model=intents.BatchResult, status_code=status.HTTP_201_CREATED,
             responses={200: {"description": "Nothing new: the list exists, or no entry could be used"}})
async def create_batch(payload: intents.BatchCreate, scope: Scope, response: Response, session: Session) -> Any:
    """Every row is added or rejected by itself. A row that is on a list already is not added again."""
    batch, new, rows = await intents.create(session, payload, user_id=scope.user_id)
    if not new:
        response.status_code = status.HTTP_200_OK
    if batch is None:
        return intents.BatchResult(batch=None, items=rows)
    (shown,) = await intents.batches_out(session, [batch])
    return intents.BatchResult(batch=shown, items=rows)


# Fixed paths before ``/{batch_id}``.


@router.get("/template", response_class=Response)
async def csv_template() -> Response:
    """A CSV with three example rows."""
    return Response(
        "\ufeff" + intents_csv.TEMPLATE, media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="calls.csv"'},
    )


@router.post("/import", response_model=list[intents_csv.ImportedRow])
async def read_csv(
    scope: Scope, file: UploadFile = File(...), timezone: str = Form("Asia/Kolkata", max_length=64)
) -> Any:
    """Read a CSV into entries to look over and edit. Stores nothing and calls nobody.

    ``timezone`` is that of the times in the file."""
    raw = await file.read(intents_csv.MAX_BYTES + 1)
    if len(raw) > intents_csv.MAX_BYTES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "the file is larger than 2 MB")
    try:
        return intents_csv.read(raw, timezone=timezone)
    except intents_csv.BadFile as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from None


@router.get("/{batch_id}", response_model=intents.BatchDetail)
async def get_batch(batch_id: str, session: Session) -> Any:
    """The list with every entry, its result, and why somebody was not called."""
    return await intents.detail(session, batch_id)


@router.post("/{batch_id}/entries", response_model=intents.BatchResult)
async def add_entries(batch_id: str, payload: intents.EntriesAdd, scope: Scope, session: Session) -> Any:
    batch = await intents.get_batch(session, batch_id, lock=True)
    rows = await intents.add(
        session, batch, payload.entries, user_id=scope.user_id, start=payload.start, sure=payload.allow_similar
    )
    (shown,) = await intents.batches_out(session, [batch])
    return intents.BatchResult(batch=shown, items=rows)


@router.get("/entries/{brief_id}", response_model=intents.EntryDetail)
async def get_entry(brief_id: str, session: Session) -> Any:
    """With the transcript of its last call."""
    return await intents.entry_detail(session, brief_id)


@router.put("/entries/{brief_id}", response_model=intents.EntryDetail)
async def update_entry(
    brief_id: str, payload: intents.EntryUpdate, scope: Scope, session: Session
) -> Any:
    """Change an entry before its call. 409 once it is being called, or if it changed since ``version``."""
    try:
        await intents.update(
            session, brief_id, payload.entry, version=payload.version, user_id=scope.user_id
        )
    except (service.Invalid, service.Conflict, ValidationError) as exc:
        raise _refused(exc) from None
    return await intents.entry_detail(session, brief_id)


@router.post("/{batch_id}/start", response_model=list[intents.RowResult])
async def start_batch(batch_id: str, session: Session) -> Any:
    """Schedule every entry that still waits. ``rejected`` ones stay as they are and say why."""
    return await intents.start(session, batch_id)


@router.post("/{batch_id}/cancel", response_model=intents.BatchDetail)
async def cancel_batch(batch_id: str, session: Session) -> Any:
    """Cancel everything that is not over. Also hangs up calls in progress."""
    await intents.cancel(session, batch_id)
    return await intents.detail(session, batch_id)


@router.post("/{batch_id}/rerun-failed", response_model=intents.BatchDetail)
async def rerun_failed(batch_id: str, scope: Scope, session: Session) -> Any:
    """Call again those who were never reached, each once however often this is asked."""
    try:
        await intents.rerun_failed(session, batch_id, user_id=scope.user_id)
    except (service.Invalid, service.Conflict) as exc:
        raise _refused(exc) from None
    return await intents.detail(session, batch_id)
