"""Tasks (§11.1 P1). P1 writes the bodies; P3's ``task.*`` tools call the same ones.

Each runs in the caller's workspace scope and commits nothing.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Task
from control_plane.personal.schemas import Source, TaskCreate, TaskStatus


async def add(
    session: AsyncSession, task: TaskCreate, *, user_id: str, source: Source, call_id: str | None = None
) -> Task:
    """Store it and emit ``task.created``. Raises :class:`~control_plane.personal.notes.LimitReached`."""
    raise NotImplementedError


async def find(
    session: AsyncSession, *, user_id: str, status: TaskStatus | None = "open", query: str | None = None,
    limit: int = 10,
) -> list[Task]:
    """Due first, then newest. ``query`` matches the title, as somebody would say it."""
    raise NotImplementedError


async def complete(session: AsyncSession, task_id: str, *, user_id: str) -> Task:
    """Emit ``task.completed``, once. Raises ``NotFound``."""
    raise NotImplementedError
