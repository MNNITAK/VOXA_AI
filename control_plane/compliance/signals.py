"""Events this package reports, without depending on them being delivered.

The outbox (``events.outbox.emit``) is F5's. Until it exists, and if it fails,
the decision that caused an event must still stand, so a lost event is logged.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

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
