"""Running what the background loops would (tests start none of them)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update

from control_plane.db.models import Call, CallBrief
from control_plane.scheduler.dialer import Dialer
from tests.db import system_session


async def park_other_dials(*call_ids: str) -> None:
    """Put off what other tests left due: the whole suite shares one database."""
    keep = select(Call.brief_id).where(Call.id.in_(call_ids), Call.brief_id.is_not(None))
    async with system_session() as session:
        await session.execute(
            update(CallBrief)
            .where(CallBrief.status == "scheduled", CallBrief.id.not_in(keep))
            .values(next_attempt_at=datetime.now(timezone.utc) + timedelta(days=3650))
        )


async def run_dials(*call_ids: str) -> None:
    """Dial these queued calls, and no others, on the registered fake backend."""
    await park_other_dials(*call_ids)
    await Dialer().drain()
