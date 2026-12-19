"""Platform-wide brakes: the kill switch, the spike breaker, concurrency, browser calls (§6.7).

Daily budgets and reservations are in :mod:`control_plane.metering.pools`, which
``MeteredLLM`` shares.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.compliance.signals import notify
from control_plane.db.locks import lock_lines
from control_plane.db.models import BriefAttempt, Call, SystemFlag, UsageLedger, Workspace
from control_plane.events.types import EventType
from control_plane.metering import pools
from control_plane.metering.pools import BudgetExceeded
from control_plane.security import ratelimit
from control_plane.tenancy.platform import platform_read
from control_plane.tenancy.queries import get_scoped
from control_plane.tenancy.scope import require_tenant_scope, system_scope
from core.briefs.contract import AttemptState
from core.config.enums import CallStatus, FinalSource, TrustLevel, UsageCategory, UsagePool, UsageSourceKind
from core.config.settings import get_settings

logger = logging.getLogger(__name__)

PAUSED_FLAG = "dialing_paused"
SPIKE_WINDOW = timedelta(minutes=60)
#: A call with less budget than this left is not worth making.
MIN_CALL_S = 60

#: An attempt in one of these holds a line, or is about to.
LIVE_ATTEMPTS = (
    AttemptState.CLAIMED,
    AttemptState.DISPATCHING,
    AttemptState.DISPATCHED,
    AttemptState.SIP_REQUESTED,
    AttemptState.ANSWERED,
)


# --------------------------------------------------------------------------- #
#  Kill switch and spike breaker
# --------------------------------------------------------------------------- #


async def set_flag(session: AsyncSession, key: str, value: Any, *, at: datetime) -> None:
    """Write a ``system_flags`` row. The caller has decided that it may."""
    await session.flush()
    stmt = insert(SystemFlag).values(key=key, value=value, updated_at=at)
    stmt = stmt.on_conflict_do_update(
        index_elements=["key"], set_={"value": stmt.excluded.value, "updated_at": stmt.excluded.updated_at}
    )
    with system_scope("compliance.flags"):
        await session.execute(stmt)


async def pause_dialing(session: AsyncSession, *, reason: str, actor: str, at: datetime) -> None:
    await set_flag(
        session, PAUSED_FLAG, {"paused": True, "reason": reason, "by": actor, "at": at.isoformat()}, at=at
    )
    logger.error("dialing paused by %s: %s", actor, reason)
    await notify(session, EventType.SYSTEM_DIALING_PAUSED, payload={"reason": reason, "by": actor})


async def resume_dialing(session: AsyncSession, *, actor: str, at: datetime) -> None:
    """The breaker counts from here on, or it would trip again on the same spending."""
    await set_flag(session, PAUSED_FLAG, {"paused": False, "by": actor, "at": at.isoformat()}, at=at)
    logger.warning("dialing resumed by %s", actor)


async def dialing_paused(session: AsyncSession) -> bool:
    """Anything but a clear "not paused" counts as paused."""
    state = await pools.flag(session, PAUSED_FLAG)
    return state is not None and not (isinstance(state, dict) and state.get("paused") is False)


async def check_spike(session: AsyncSession, now: datetime) -> bool:
    """Pause dialing when the last hour cost more than ``GLOBAL_HOURLY_SPIKE_USD``."""
    since = now - SPIKE_WINDOW
    state = await pools.flag(session, PAUSED_FLAG)
    if isinstance(state, dict) and state.get("at"):
        since = max(since, datetime.fromisoformat(state["at"]))
    with platform_read():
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
    await notify(session, EventType.SYSTEM_SPIKE_BREAKER, payload={"spent_usd": round(spent, 4)})
    await pause_dialing(session, reason=reason, actor="system:spike_breaker", at=now)
    return True


# --------------------------------------------------------------------------- #
#  Concurrency
# --------------------------------------------------------------------------- #


def is_live():
    """SQL: this call (outer-joined to its attempt) holds a line right now."""
    return or_(
        BriefAttempt.state.in_(LIVE_ATTEMPTS),
        and_(
            Call.attempt_id.is_(None),
            Call.status.in_((CallStatus.DIALING, CallStatus.RINGING, CallStatus.IN_PROGRESS)),
            Call.ended_at.is_(None),
            Call.final_source == FinalSource.NONE,
        ),
    )


@dataclass(frozen=True)
class Lines:
    """Calls in progress, without the one being decided about."""

    total: int = 0
    #: To somebody else than the user.
    others: int = 0
    workspace_self: int = 0
    workspace_others: int = 0


async def lines_in_use(session: AsyncSession, *, workspace_id: str, call_id: str) -> Lines:
    # At most MAX_CONCURRENT_CALLS rows, so they are counted here.
    with platform_read():
        rows = (
            await session.execute(
                select(Call.workspace_id, Call.attempt_id, BriefAttempt.effective_purpose)
                .outerjoin(BriefAttempt, BriefAttempt.id == Call.attempt_id)
                .where(is_live(), Call.id != call_id)
            )
        ).all()
    total = others = mine = mine_others = 0
    for owner, attempt_id, purpose in rows:
        to_self = purpose == "personal_self"
        total += 1
        others += not to_self
        # Browser and inbound calls use a line but are not calls the workspace placed.
        if owner == workspace_id and attempt_id is not None:
            mine += to_self
            mine_others += not to_self
    return Lines(total, others, mine, mine_others)


# --------------------------------------------------------------------------- #
#  Browser calls
# --------------------------------------------------------------------------- #


def web_calls_per_day() -> int:
    """For a sandbox workspace; an approved one is limited by its budget."""
    return int(pools.limit(get_settings().web_daily_calls))


def calls_per_day() -> int:
    """Phone calls of the whole platform."""
    return int(pools.limit(get_settings().global_daily_calls))


async def admit_web_call(session: AsyncSession, *, call_id: str, seconds: int, now: datetime) -> int:
    """Book a browser call, or raise :class:`BudgetExceeded`. Returns how long it may last."""
    workspace_id = require_tenant_scope().workspace_id
    await session.flush()
    await lock_lines(session)
    workspace = (
        await session.execute(select(Workspace).where(Workspace.id == workspace_id))
    ).scalar_one_or_none()
    if workspace is None or not workspace.is_active or workspace.trust_level not in (
        TrustLevel.SANDBOX, TrustLevel.APPROVED,
    ):
        raise BudgetExceeded("WORKSPACE_SUSPENDED")
    approved = workspace.trust_level == TrustLevel.APPROVED
    pool = UsagePool.APPROVED if approved else UsagePool.SANDBOX
    if not approved:
        # Every start counts, connected or not: each one opens a room.
        if not await ratelimit.hit(
            session, f"webcall:{workspace_id}", limit=web_calls_per_day(),
            window_s=ratelimit.DAY_S, now=now,
        ):
            raise BudgetExceeded("USER_CAP_CALLS", "no browser calls are left for today")
    left = await pools.remaining(session, workspace_id=workspace_id, pool=pool, at=now, leave_out=call_id)
    shortest = min(seconds, MIN_CALL_S)
    if pools.affordable_seconds(left.pool_usd) < shortest:
        raise BudgetExceeded("GLOBAL_POOL_EXHAUSTED", "the service has used its budget for today")
    if pools.affordable_seconds(left.usd) < shortest:
        raise BudgetExceeded("USER_CAP_USD", "today's budget for this workspace is used up")
    granted = int(min(seconds, pools.affordable_seconds(min(left.usd, left.pool_usd))))
    await pools.reserve_call(
        session, workspace_id=workspace_id, pool=pool, at=now,
        source_kind=UsageSourceKind.WEB_CALL, source_id=call_id, seconds=granted,
    )
    return granted


async def granted_seconds(session: AsyncSession, call_id: str) -> int:
    """How long an admitted browser call may last; 0 if it never was."""
    call = await get_scoped(session, Call, call_id)
    if call is None:
        return 0
    booked = (
        await session.execute(
            select(UsageLedger.amount).where(
                UsageLedger.workspace_id == call.workspace_id,
                UsageLedger.source_kind == UsageSourceKind.WEB_CALL,
                UsageLedger.source_id == call_id,
                UsageLedger.category == UsageCategory.SECONDS,
            )
        )
    ).scalar_one_or_none()
    return int(booked or 0)


__all__ = [
    "LIVE_ATTEMPTS",
    "MIN_CALL_S",
    "PAUSED_FLAG",
    "BudgetExceeded",
    "Lines",
    "admit_web_call",
    "calls_per_day",
    "check_spike",
    "dialing_paused",
    "granted_seconds",
    "is_live",
    "lines_in_use",
    "pause_dialing",
    "resume_dialing",
    "set_flag",
    "web_calls_per_day",
]
