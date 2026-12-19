"""Fixed-window counters in Postgres (``rate_limits``, ARCHITECTURE §6.7)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import RateLimit
from control_plane.tenancy import system_scope

#: India has no daylight saving; daily quotas reset at local midnight (§3.2).
IST = timezone(timedelta(hours=5, minutes=30))
HOUR_S = 3600
DAY_S = 86_400


def window_start(now: datetime, window_s: int) -> datetime:
    """Start of the window holding ``now``. Days begin at midnight IST."""
    offset = int(IST.utcoffset(None).total_seconds()) if window_s >= DAY_S else 0
    local = int(now.timestamp()) + offset
    return datetime.fromtimestamp(local - local % window_s - offset, tz=timezone.utc)


async def hit(session: AsyncSession, key: str, *, limit: int, window_s: int, now: datetime) -> bool:
    """Count one use of ``key``; False once ``limit`` is exceeded.

    One atomic upsert, so parallel requests cannot both take the last slot. The
    caller must commit: a rolled-back hit was not counted.
    """
    stmt = (
        insert(RateLimit)
        .values(key=key[:200], window_start=window_start(now, window_s), count=1)
        .on_conflict_do_update(
            index_elements=[RateLimit.key, RateLimit.window_start],
            set_={"count": RateLimit.count + 1},
        )
        .returning(RateLimit.count)
    )
    # A platform table: writable only in a system scope (§2.2).
    with system_scope("ratelimit"):
        count = (await session.execute(stmt)).scalar_one()
    return count <= limit
