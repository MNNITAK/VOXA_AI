"""Fixed-window counters in Postgres (``rate_limits``, ARCHITECTURE §6.7)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import RateLimit
from control_plane.tenancy import system_scope

#: India has no daylight saving; daily quotas reset at local midnight (§3.2).
IST = timezone(timedelta(hours=5, minutes=30))
HOUR_S = 3600
DAY_S = 86_400
#: One window for good, for limits that never reset.
FOREVER_S = 0


def window_start(now: datetime, window_s: int) -> datetime:
    """Start of the window holding ``now``. Days begin at midnight IST."""
    if window_s == FOREVER_S:
        # Ahead of any clean-up of old windows.
        return datetime(2100, 1, 1, tzinfo=timezone.utc)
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
    # A platform table, so a system scope (§2.2). Nothing of the tenant's may be
    # written in it.
    await session.flush()
    with system_scope("ratelimit"):
        count = (await session.execute(stmt)).scalar_one()
    return count <= limit


def _row(key: str, window_s: int, now: datetime) -> tuple:
    return RateLimit.key == key[:200], RateLimit.window_start == window_start(now, window_s)


async def exhausted(session: AsyncSession, key: str, *, limit: int, window_s: int, now: datetime) -> bool:
    """Whether the next :func:`hit` would be refused. Counts nothing."""
    await session.flush()
    with system_scope("ratelimit"):
        count = (
            await session.execute(select(RateLimit.count).where(*_row(key, window_s, now)))
        ).scalar_one_or_none()
    return (count or 0) >= limit


async def give_back(session: AsyncSession, key: str, *, window_s: int, now: datetime) -> None:
    """Undo one :func:`hit` for something that certainly did not happen."""
    stmt = (
        update(RateLimit)
        .where(*_row(key, window_s, now), RateLimit.count > 0)
        .values(count=RateLimit.count - 1)
        .execution_options(synchronize_session=False)
    )
    await session.flush()
    with system_scope("ratelimit"):
        await session.execute(stmt)
