"""Tasks (§11.1 P1). The dashboard and P3's ``task.*`` tools use the same ones.

Each runs in the caller's workspace scope and commits nothing.
"""

from __future__ import annotations

from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Task
from control_plane.events import outbox
from control_plane.events.types import EventType
from control_plane.personal import words
from control_plane.personal.notes import LimitReached
from control_plane.personal.schemas import Source, TaskCreate, TaskStatus, TaskUpdate
from control_plane.tenancy.queries import NotFound, require_scoped
from core.utils.clock import Clock, system_clock

MAX_OPEN = 1_000


async def add(
    session: AsyncSession, task: TaskCreate, *, user_id: str, source: Source, call_id: str | None = None
) -> Task:
    """Store it and emit ``task.created``. Raises :class:`~control_plane.personal.notes.LimitReached`."""
    held = await session.execute(
        select(func.count(Task.id)).where(Task.user_id == user_id, Task.status == "open")
    )
    if held.scalar_one() >= MAX_OPEN:
        raise LimitReached(f"You have {MAX_OPEN} open tasks, which is the most you can keep. Finish some first.")
    row = Task(user_id=user_id, source=source, call_id=call_id, status="open", **task.model_dump())
    session.add(row)
    await session.flush()
    await outbox.emit(
        session, EventType.TASK_CREATED, subject_type="task", subject_id=row.id,
        payload={
            "task_id": row.id, "title": row.title, "call_id": call_id,
            "due_at": row.due_at.isoformat() if row.due_at else None,
        },
    )
    return row


async def get(session: AsyncSession, task_id: str, *, user_id: str, for_update: bool = False) -> Task:
    task = await require_scoped(session, Task, task_id, for_update=for_update)
    if task.user_id != user_id:
        raise NotFound(f"task {task_id} not found")
    return task


async def page(
    session: AsyncSession, *, user_id: str, status: TaskStatus | None = None, query: str | None = None,
    limit: int = 50, offset: int = 0,
) -> tuple[list[Task], int]:
    """Open ones first, then by when they are due, then newest."""
    where, order = [Task.user_id == user_id], []
    if status:
        where.append(Task.status == status)
    if query and query.strip():
        matched = words.match(query, Task.title)
        if matched is None:
            return [], 0
        where.append(matched[0])
        order.append(matched[1].desc())
    total = (await session.execute(select(func.count(Task.id)).where(*where))).scalar_one()
    rows = await session.execute(
        select(Task)
        .where(*where)
        .order_by(
            *order, case((Task.status == "open", 0), else_=1), Task.due_at.asc().nulls_last(),
            Task.created_at.desc(), Task.id,
        )
        .limit(limit)
        .offset(offset)
    )
    return list(rows.scalars()), total


async def find(
    session: AsyncSession, *, user_id: str, status: TaskStatus | None = "open", query: str | None = None,
    limit: int = 10,
) -> list[Task]:
    """Due first, then newest. ``query`` matches the title, as somebody would say it."""
    return (await page(session, user_id=user_id, status=status, query=query, limit=limit))[0]


async def update(
    session: AsyncSession, task_id: str, changes: TaskUpdate, *, user_id: str, clock: Clock = system_clock
) -> Task:
    task = await get(session, task_id, user_id=user_id, for_update=True)
    fields = changes.model_dump(exclude_unset=True)
    status = fields.pop("status", None)
    for name, value in fields.items():
        if value is not None or name in ("notes", "due_at"):
            setattr(task, name, value)
    if status and status != task.status:
        task.status = status
        task.completed_at = clock.now() if status == "done" else None
        if status == "done":
            await session.flush()
            await outbox.emit(
                session, EventType.TASK_COMPLETED, subject_type="task", subject_id=task.id,
                payload={"task_id": task.id, "title": task.title},
            )
    await session.flush()
    return task


async def complete(
    session: AsyncSession, task_id: str, *, user_id: str, clock: Clock = system_clock
) -> Task:
    """Emit ``task.completed``, once. Raises ``NotFound``."""
    return await update(session, task_id, TaskUpdate(status="done"), user_id=user_id, clock=clock)
