"""Notes: kept, and found by word (§11.1 P1).

P3's ``note.add`` and ``note.search`` call these from a call, the API from the
dashboard. Each runs in the caller's workspace scope and commits nothing. Search
by meaning joins when the embedder service exists (B1); ``notes.embedding`` is
empty until then.
"""

from __future__ import annotations

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Note
from control_plane.events import outbox
from control_plane.events.types import EventType
from control_plane.personal import words
from control_plane.personal.schemas import NoteCreate, NoteUpdate, Source
from control_plane.tenancy.queries import NotFound, require_scoped

MAX_NOTES = 2_000


class LimitReached(Exception):
    """The account holds as many as it may. The message is for the user."""


async def add(
    session: AsyncSession, note: NoteCreate, *, user_id: str, source: Source, call_id: str | None = None
) -> Note:
    """Store it and emit ``note.created``. Raises :class:`LimitReached`."""
    held = await session.execute(select(func.count(Note.id)).where(Note.user_id == user_id))
    if held.scalar_one() >= MAX_NOTES:
        raise LimitReached(f"You have {MAX_NOTES} notes, which is the most you can keep. Delete some first.")
    row = Note(user_id=user_id, source=source, call_id=call_id, **note.model_dump())
    session.add(row)
    await session.flush()
    # The text stays here: events leave the platform through webhooks.
    await outbox.emit(
        session, EventType.NOTE_CREATED, subject_type="note", subject_id=row.id,
        payload={"note_id": row.id, "source": source, "call_id": call_id},
    )
    return row


async def get(session: AsyncSession, note_id: str, *, user_id: str) -> Note:
    note = await require_scoped(session, Note, note_id)
    if note.user_id != user_id:
        raise NotFound(f"note {note_id} not found")
    return note


async def update(session: AsyncSession, note_id: str, changes: NoteUpdate, *, user_id: str) -> Note:
    note = await get(session, note_id, user_id=user_id)
    for name, value in changes.model_dump(exclude_unset=True).items():
        if value is not None or name == "title":
            setattr(note, name, value)
    await session.flush()
    return note


async def page(
    session: AsyncSession, *, user_id: str, query: str | None = None, tag: str | None = None,
    limit: int = 50, offset: int = 0,
) -> tuple[list[Note], int]:
    """Best first with ``query``, newest first without. And how many there are in all."""
    where, order = [Note.user_id == user_id], []
    if query and query.strip():
        matched = words.match(query, Note.title, Note.body)
        if matched is None:
            return [], 0
        where.append(matched[0])
        order.append(matched[1].desc())
    if tag:
        where.append(Note.tags.contains([tag]))
    total = (await session.execute(select(func.count(Note.id)).where(*where))).scalar_one()
    rows = await session.execute(
        select(Note).where(*where).order_by(*order, Note.created_at.desc(), Note.id).limit(limit).offset(offset)
    )
    return list(rows.scalars()), total


async def search(session: AsyncSession, query: str, *, user_id: str, limit: int = 5) -> list[Note]:
    """Those with the most of the words first."""
    return (await page(session, user_id=user_id, query=query, limit=limit))[0]
