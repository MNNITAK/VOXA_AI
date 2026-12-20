"""Daily budgets: what is left of them, and reservations against them (ARCHITECTURE §6.7).

Three ceilings apply to everything that costs money: what one workspace may
spend in a day, what the platform may spend in a day from the same pool, and
what the platform may spend ever. All are read from ``usage_ledger``.

**Reserve first.** Whoever wants to spend takes :func:`~control_plane.db.locks.lock_lines`, asks
:func:`remaining` and writes its estimate to the ledger in the same transaction.
The next one waits for that commit and then sees the estimate, so requests made
at the same moment cannot share the last cent. The actual cost replaces the
estimate later (``ledger.upsert_usage`` sets, it does not add).

The compliance gate (calls) and :class:`~control_plane.metering.llm.MeteredLLM`
both work through here.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass, fields, replace
from datetime import datetime
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import SystemFlag, UsageLedger
from control_plane.metering.ledger import ledger_day, upsert_usage
from control_plane.tenancy.scope import system_scope
from core.config.enums import UsageCategory, UsagePool, UsageSourceKind
from core.config.settings import get_settings

#: ``system_flags`` keys. ``caps:{workspace_id}`` holds one workspace's own caps:
#: not in ``workspaces.settings``, which a tenant may write.
POOLS_FLAG = "pools"
CAPS_FLAG = "caps:"
#: An admin's lifetime cap in USD, instead of ``LIFETIME_CAP_USD``.
LIFETIME_FLAG = "lifetime_cap_usd"

#: What counts against the caps on phone calls and their minutes.
PHONE_KINDS = (UsageSourceKind.CALL, UsageSourceKind.VERIFICATION)


class BudgetExceeded(Exception):
    """Refused before spending: a workspace cap or a global pool is exhausted."""

    def __init__(self, reason_code: str, detail: str = "") -> None:
        super().__init__(f"{reason_code}: {detail}" if detail else reason_code)
        #: A :class:`~control_plane.compliance.gate.ReasonCode` value, e.g.
        #: ``GLOBAL_POOL_EXHAUSTED`` or ``USER_CAP_USD``.
        self.reason_code = reason_code


@dataclass(frozen=True)
class Caps:
    """One workspace's limits per day in one pool. ``None``: not limited."""

    calls: float | None = None
    minutes: float | None = None
    usd: float | None = None
    #: Third-party calls at the same moment.
    concurrent: float = 1


@dataclass(frozen=True)
class Remaining:
    """What is left today. Infinite where nothing is limited."""

    calls: float
    seconds: float
    usd: float
    global_calls: float
    #: Of the pool today or of the lifetime cap, whichever is less.
    pool_usd: float


# --------------------------------------------------------------------------- #
#  Limits
# --------------------------------------------------------------------------- #


def limit(value: Any) -> float:
    """A stored limit. Anything that is not a plain number of 0 or more raises, and so refuses."""
    if isinstance(value, bool) or not isinstance(value, int | float) or not math.isfinite(value) or value < 0:
        raise ValueError(f"not a limit: {value!r}")
    return float(value)


async def flag(session: AsyncSession, key: str) -> Any:
    """A ``system_flags`` value, or None."""
    return (
        await session.execute(select(SystemFlag.value).where(SystemFlag.key == key))
    ).scalar_one_or_none()


def _overrides(value: Any) -> Mapping[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"not a mapping of limits: {value!r}")
    return value


async def pool_limits(session: AsyncSession) -> dict[UsagePool, float]:
    """USD per day for the whole platform: the settings, or what an admin set since."""
    settings = get_settings()
    stored = _overrides(await flag(session, POOLS_FLAG))
    defaults = {
        UsagePool.SELF: settings.pool_self_usd,
        UsagePool.SANDBOX: settings.pool_sandbox_usd,
        UsagePool.APPROVED: settings.pool_approved_usd,
        UsagePool.PLATFORM: settings.pool_platform_usd,
    }
    return {pool: limit(stored.get(str(pool), default)) for pool, default in defaults.items()}


async def lifetime_cap(session: AsyncSession) -> float:
    """USD the platform may spend ever: the setting, or what an admin set since."""
    stored = await flag(session, LIFETIME_FLAG)
    return limit(get_settings().lifetime_cap_usd if stored is None else stored)


async def lifetime_spent(session: AsyncSession, *, leave_out: str | None = None) -> float:
    return await total(session, category=UsageCategory.USD, at=None, leave_out=leave_out)


async def workspace_caps(session: AsyncSession, workspace_id: str, pool: UsagePool) -> Caps:
    settings = get_settings()
    caps = {
        UsagePool.SELF: Caps(settings.self_daily_calls, settings.self_daily_minutes, settings.self_daily_usd),
        UsagePool.SANDBOX: Caps(usd=settings.sandbox_daily_usd),
        UsagePool.APPROVED: Caps(
            settings.approved_daily_calls, settings.approved_daily_minutes, settings.approved_daily_usd
        ),
        # Verification and admin work: the global pool is the limit.
        UsagePool.PLATFORM: Caps(),
    }[pool]
    stored = _overrides(_overrides(await flag(session, f"{CAPS_FLAG}{workspace_id}")).get(str(pool)))
    known = {field.name for field in fields(Caps)}
    if unknown := set(stored) - known:
        raise ValueError(f"unknown caps {sorted(unknown)} for workspace {workspace_id}")
    return replace(caps, **{name: limit(value) for name, value in stored.items()})


# --------------------------------------------------------------------------- #
#  Usage
# --------------------------------------------------------------------------- #


async def total(
    session: AsyncSession,
    *,
    category: UsageCategory,
    at: datetime | None,
    workspace_id: str | None = None,
    pool: UsagePool | None = None,
    kinds: tuple[UsageSourceKind, ...] | None = None,
    leave_out: str | None = None,
) -> float:
    """Usage on the day of ``at``, or ever if None; of every workspace unless one is named.

    Reservations are included.
    ``leave_out`` is the source being decided about, whose own earlier estimate
    must not count against it.
    """
    stmt = select(func.coalesce(func.sum(UsageLedger.amount), 0)).where(
        UsageLedger.category == str(category)
    )
    if at is not None:
        stmt = stmt.where(UsageLedger.day == ledger_day(at))
    if workspace_id is not None:
        stmt = stmt.where(UsageLedger.workspace_id == workspace_id)
    if pool is not None:
        stmt = stmt.where(UsageLedger.pool == str(pool))
    if kinds is not None:
        stmt = stmt.where(UsageLedger.source_kind.in_([str(kind) for kind in kinds]))
    if leave_out is not None:
        stmt = stmt.where(UsageLedger.source_id != leave_out)
    await session.flush()
    with system_scope("metering.totals"):
        return float((await session.execute(stmt)).scalar_one())


async def remaining(
    session: AsyncSession,
    *,
    workspace_id: str,
    pool: UsagePool,
    at: datetime,
    leave_out: str | None = None,
    reserve: float = 0.0,
) -> Remaining:
    """What ``workspace_id`` may still use today, leaving the share ``reserve`` of every limit alone. Only final under :func:`~control_plane.db.locks.lock_lines`."""
    caps = await workspace_caps(session, workspace_id, pool)
    own = {"workspace_id": workspace_id, "pool": pool, "at": at, "leave_out": leave_out}

    async def left(cap: float | None, category: UsageCategory, **only: Any) -> float:
        if cap is None:
            return math.inf
        return cap * (1 - reserve) - await total(session, category=category, **own, **only)

    return Remaining(
        calls=await left(caps.calls, UsageCategory.CALLS, kinds=PHONE_KINDS),
        seconds=await left(
            None if caps.minutes is None else caps.minutes * 60, UsageCategory.SECONDS, kinds=PHONE_KINDS
        ),
        usd=await left(caps.usd, UsageCategory.USD),
        global_calls=limit(get_settings().global_daily_calls) * (1 - reserve)
        - await total(session, category=UsageCategory.CALLS, at=at, kinds=PHONE_KINDS, leave_out=leave_out),
        pool_usd=min(
            (await pool_limits(session))[pool] * (1 - reserve)
            - await total(session, category=UsageCategory.USD, at=at, pool=pool, leave_out=leave_out),
            await lifetime_cap(session) - await lifetime_spent(session, leave_out=leave_out),
        ),
    )


async def reserve_call(
    session: AsyncSession,
    *,
    workspace_id: str,
    pool: UsagePool,
    at: datetime,
    source_kind: UsageSourceKind,
    source_id: str,
    seconds: float,
) -> None:
    """Book a call at its full length. ``briefs.lifecycle`` replaces it with what it used."""
    for category, amount in (
        (UsageCategory.CALLS, 1),
        (UsageCategory.SECONDS, seconds),
        (UsageCategory.USD, round(call_cost(seconds), 6)),
    ):
        await upsert_usage(
            session,
            workspace_id=workspace_id,
            at=at,
            source_kind=source_kind,
            source_id=source_id,
            category=category,
            pool=pool,
            amount=amount,
        )


async def booked(
    session: AsyncSession, source_id: str, category: UsageCategory = UsageCategory.USD
) -> float:
    """What the ledger holds for this call."""
    found = await session.execute(
        select(func.coalesce(func.sum(UsageLedger.amount), 0)).where(
            UsageLedger.source_id == source_id,
            UsageLedger.source_kind.in_([UsageSourceKind.CALL, UsageSourceKind.WEB_CALL]),
            UsageLedger.category == category,
        )
    )
    return float(found.scalar_one())


async def release(session: AsyncSession, source_id: str, *, kinds: tuple[UsageSourceKind, ...]) -> None:
    """What was booked was never used."""
    await session.execute(
        update(UsageLedger)
        .where(UsageLedger.source_id == source_id, UsageLedger.source_kind.in_([str(k) for k in kinds]))
        .values(amount=0)
        .execution_options(synchronize_session=False)
    )


def _rate() -> float:
    rate = limit(get_settings().call_cost_per_minute_usd)
    if rate == 0:
        raise ValueError("CALL_COST_PER_MINUTE_USD is 0, so no budget would hold")
    return rate


def call_cost(seconds: float) -> float:
    """What a call of this length is estimated to cost, in USD."""
    return seconds / 60 * _rate()


def affordable_seconds(usd: float) -> float:
    return usd / _rate() * 60


__all__ = [
    "booked",
    "CAPS_FLAG",
    "LIFETIME_FLAG",
    "POOLS_FLAG",
    "BudgetExceeded",
    "Caps",
    "Remaining",
    "affordable_seconds",
    "call_cost",
    "flag",
    "lifetime_cap",
    "lifetime_spent",
    "limit",
    "pool_limits",
    "release",
    "remaining",
    "reserve_call",
    "total",
    "workspace_caps",
]
