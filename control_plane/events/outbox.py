"""``emit()``: write an event to the outbox (ARCHITECTURE §8). Signature frozen in W0-1; F5 implements.

``emit`` inserts an ``events`` row **in the caller's transaction** (so an
event exists if and only if the change that caused it committed), stamps the
workspace from the current scope, and issues ``NOTIFY voxa_events``. The
scheduler's ``outbox_loop`` dispatches it to internal handler jobs (keyed
``{job}:{event_uid}``) and to the same workspace's webhook subscriptions.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Event
from control_plane.events.types import EventType


async def emit(
    session: AsyncSession,
    type: EventType,
    *,
    subject_type: str | None = None,
    subject_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> Event:
    """Record an event. ``system.*`` events may be emitted only in a system scope."""
    raise NotImplementedError("the event outbox is implemented by F5 (feat/f5-briefs-events)")
