"""Usage ledger writes (ARCHITECTURE §3.2 ``usage_ledger``, finding 16).

Writers upsert the **absolute** value for one ``(source_kind, source_id,
category)``. Re-finalising a call or re-running its analysis rewrites the row,
so totals never double-count. The day is the IST calendar day of the usage.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import UsageLedger
from core.config.enums import UsageCategory, UsagePool, UsageSourceKind

LEDGER_TZ = ZoneInfo("Asia/Kolkata")


def ledger_day(at: datetime) -> date:
    """The IST calendar day caps are counted against."""
    if at.tzinfo is None:
        raise ValueError("ledger_day needs an aware datetime")
    return at.astimezone(LEDGER_TZ).date()


async def upsert_usage(
    session: AsyncSession,
    *,
    workspace_id: str,
    at: datetime,
    source_kind: UsageSourceKind | str,
    source_id: str,
    category: UsageCategory | str,
    pool: UsagePool | str,
    amount: Decimal | float | int,
) -> None:
    """Set (not add) the usage of one source in one category."""
    stmt = insert(UsageLedger).values(
        workspace_id=workspace_id,
        day=ledger_day(at),
        source_kind=str(source_kind),
        source_id=source_id,
        category=str(category),
        pool=str(pool),
        amount=Decimal(str(amount)),
        updated_at=at,
    )
    stmt = stmt.on_conflict_do_update(
        constraint="uq_usage_source",
        set_={
            "amount": stmt.excluded.amount,
            "pool": stmt.excluded.pool,
            "updated_at": stmt.excluded.updated_at,
        },
    )
    await session.execute(stmt)
