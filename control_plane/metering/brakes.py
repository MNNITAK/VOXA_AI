"""What stops all spending at once: the kill switch, the spike breaker and the
lifetime budget's warnings (ARCHITECTURE §6.7).

They cover everything that costs money: phone calls, browser calls, transfers,
language models and provider tests. Budgets are in :mod:`control_plane.metering.pools`.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import SystemFlag, UsageLedger
from control_plane.events.outbox import emit
from control_plane.events.types import EventType
from control_plane.metering import pools
from control_plane.tenancy.scope import system_scope
from core.config.enums import UsageCategory
from core.config.settings import get_settings

logger = logging.getLogger(__name__)

PAUSED_FLAG = "dialing_paused"
SPIKE_WINDOW = timedelta(minutes=60)
#: Shares of the lifetime cap, in percent, at which the operators are warned.
WARN_AT = (50, 80)
#: The last warning given: ``{"cap": usd, "percent": 50}``.
WARNED_FLAG = "lifetime_warned"


async def set_flag(session: AsyncSession, key: str, value: Any, *, at: datetime) -> None:
    """Write a ``system_flags`` row. The caller has decided that it may."""
    await session.flush()
    stmt = insert(SystemFlag).values(key=key, value=value, updated_at=at)
    stmt = stmt.on_conflict_do_update(
        index_elements=["key"], set_={"value": stmt.excluded.value, "updated_at": stmt.excluded.updated_at}
    )
    with system_scope("metering.flags"):
        await session.execute(stmt)


async def _alert(session: AsyncSession, type: EventType, payload: dict[str, Any]) -> None:
    """Tell the operators. What caused it stands even if this fails."""
    try:
        await session.flush()
        with system_scope("metering.alert"):
            async with session.begin_nested():
                await emit(session, type, payload=payload)
    except Exception:  # noqa: BLE001
        logger.exception("event %s not sent", type)


async def pause_dialing(session: AsyncSession, *, reason: str, actor: str, at: datetime) -> None:
    await set_flag(
        session, PAUSED_FLAG, {"paused": True, "reason": reason, "by": actor, "at": at.isoformat()}, at=at
    )
    logger.error("dialing paused by %s: %s", actor, reason)
    await _alert(session, EventType.SYSTEM_DIALING_PAUSED, {"reason": reason, "by": actor})


async def resume_dialing(session: AsyncSession, *, actor: str, at: datetime) -> None:
    """The breaker counts from here on, or it would trip again on the same spending."""
    await set_flag(session, PAUSED_FLAG, {"paused": False, "by": actor, "at": at.isoformat()}, at=at)
    logger.warning("dialing resumed by %s", actor)


async def dialing_paused(session: AsyncSession) -> bool:
    """Anything but a clear "not paused" counts as paused."""
    state = await pools.flag(session, PAUSED_FLAG)
    return state is not None and not (isinstance(state, dict) and state.get("paused") is False)


async def check_spike(session: AsyncSession, now: datetime) -> bool:
    """Pause everything when the last hour cost more than ``GLOBAL_HOURLY_SPIKE_USD``."""
    since = now - SPIKE_WINDOW
    state = await pools.flag(session, PAUSED_FLAG)
    if isinstance(state, dict) and state.get("at"):
        since = max(since, datetime.fromisoformat(state["at"]))
    await session.flush()
    with system_scope("metering.spike"):
        spent = float(
            (
                await session.execute(
                    select(func.coalesce(func.sum(UsageLedger.amount), 0)).where(
                        UsageLedger.category == UsageCategory.USD, UsageLedger.updated_at > since
                    )
                )
            ).scalar_one()
        )
    ceiling = pools.limit(get_settings().global_hourly_spike_usd)
    if spent <= ceiling:
        return False
    reason = f"${spent:.2f} in the last hour is more than ${ceiling:.2f}"
    await _alert(session, EventType.SYSTEM_SPIKE_BREAKER, {"spent_usd": round(spent, 4)})
    await pause_dialing(session, reason=reason, actor="system:spike_breaker", at=now)
    return True


async def stopped(session: AsyncSession, now: datetime) -> bool:
    """Ask before booking anything, under :func:`~control_plane.db.locks.lock_lines`.

    Commit also when this says True: it may have tripped the breaker just now.
    """
    return await dialing_paused(session) or await check_spike(session, now)


async def warn_lifetime(session: AsyncSession, now: datetime) -> None:
    """Call after booking. Warns once at each of :data:`WARN_AT`, and again for a new cap."""
    cap, spent = await pools.lifetime_cap(session), await pools.lifetime_spent(session)
    reached = max((share for share in WARN_AT if cap and spent * 100 >= cap * share), default=0)
    if not reached:
        return
    last = await pools.flag(session, WARNED_FLAG)
    if isinstance(last, dict) and last.get("cap") == cap and last.get("percent", 0) >= reached:
        return
    await set_flag(session, WARNED_FLAG, {"cap": cap, "percent": reached}, at=now)
    logger.error("%d%% of the lifetime budget is used: $%.2f of $%.2f", reached, spent, cap)
    await _alert(
        session, EventType.SYSTEM_BUDGET_WARNING,
        {"percent": reached, "spent_usd": round(spent, 2), "cap_usd": cap},
    )


__all__ = [
    "PAUSED_FLAG",
    "WARN_AT",
    "check_spike",
    "dialing_paused",
    "pause_dialing",
    "resume_dialing",
    "set_flag",
    "stopped",
    "warn_lifetime",
]
