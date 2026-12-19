"""Notes: kept, and found by word and by meaning (§11.1 P1). P1 writes the bodies.

P3's ``note.add`` and ``note.search`` call these from a call, the API from the
dashboard. Each runs in the caller's workspace scope and commits nothing.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Note
from control_plane.personal.schemas import NoteCreate, Source


class LimitReached(Exception):
    """The account holds as many as it may. The message is for the user."""


async def add(
    session: AsyncSession, note: NoteCreate, *, user_id: str, source: Source, call_id: str | None = None
) -> Note:
    """Store it, emit ``note.created`` and enqueue :data:`NOTE_EMBED_JOB`. Under
    150 ms: nothing waits for the embedder. Raises :class:`LimitReached`."""
    raise NotImplementedError


async def search(session: AsyncSession, query: str, *, user_id: str, limit: int = 5) -> list[Note]:
    """Best first, by words and by meaning. Under 250 ms; by words alone when the
    embedder is away or a note has no embedding yet."""
    raise NotImplementedError
