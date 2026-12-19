"""What this package tells the rest: events, and briefs it has ended.

The only place here that knows F5's outbox (``events.outbox.emit``) and
``briefs.completion``. TEMPORARY(F5): until they are merged, nothing is sent.
Also afterwards, the decision that caused an event must stand if sending fails,
so a lost event is logged.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import CallBrief
from control_plane.events.outbox import emit
from control_plane.events.types import EventType
from control_plane.tenancy.scope import system_scope

logger = logging.getLogger(__name__)


async def notify(
    session: AsyncSession,
    type: EventType,
    *,
    subject_type: str | None = None,
    subject_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    async def send() -> None:
        async with session.begin_nested():
            await emit(session, type, subject_type=subject_type, subject_id=subject_id, payload=payload)

    try:
        if type.admin_only:
            await session.flush()
            with system_scope("compliance.alert"):
                await send()
        else:
            await send()
    except NotImplementedError:
        logger.warning("event %s (%s %s) not sent: there is no outbox yet", type, subject_type, subject_id)
    except Exception:  # noqa: BLE001
        logger.exception("event %s (%s %s) not sent", type, subject_type, subject_id)


async def brief_closed(session: AsyncSession, brief: CallBrief, *, now: datetime) -> None:
    """Call once after giving a brief a terminal status *without* ``lifecycle.finalise``,
    which reports the briefs it ends itself. Needs the brief's tenant scope and its row lock."""
    try:
        from control_plane.briefs import completion
    except ImportError:
        logger.warning("brief %s: its end was not reported: briefs.completion is not there yet", brief.id)
        return
    try:
        async with session.begin_nested():
            await completion.closed(session, brief, now=now)
    except Exception:  # noqa: BLE001
        logger.exception("brief %s: its end was not reported", brief.id)
