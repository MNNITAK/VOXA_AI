"""Per-source usage ledger (migration 0008, ARCHITECTURE §3.2, finding 16).

Writers **upsert the absolute value** for a ``(source_kind, source_id,
category)``: re-running finalise or analysis for a call rewrites its row
instead of adding to it, so nothing is ever double-counted. Daily totals are
plain ``SUM`` over ``(workspace_id, day)``; global totals per pool go through
``platform_read()``.
"""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import BigInteger, Date, DateTime, Index, Numeric, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from control_plane.db.models.base import Base, WorkspaceMixin, _now


class UsageLedger(Base, WorkspaceMixin):
    __tablename__ = "usage_ledger"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    #: Calendar day in IST - the beta's caps reset at Indian midnight.
    day: Mapped[date] = mapped_column(Date, nullable=False)
    #: call / llm / sim / web_call / verification (:class:`UsageSourceKind`).
    source_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    source_id: Mapped[str] = mapped_column(String(64), nullable=False)
    #: calls / seconds / usd (:class:`UsageCategory`).
    category: Mapped[str] = mapped_column(String(16), nullable=False)
    #: self / sandbox / approved / platform (:class:`UsagePool`).
    pool: Mapped[str] = mapped_column(String(16), nullable=False)
    amount: Mapped[Decimal] = mapped_column(Numeric(18, 6), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )

    __table_args__ = (
        UniqueConstraint("source_kind", "source_id", "category", name="uq_usage_source"),
        Index("ix_usage_workspace_day", "workspace_id", "day"),
        Index("ix_usage_day_pool", "day", "pool"),
    )
