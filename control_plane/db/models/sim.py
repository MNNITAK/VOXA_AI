"""Quality checks: simulated calls against an agent (migration 0019, §11.2 B2)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Float, ForeignKey, Index, Integer, String, Text, UniqueConstraint
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from control_plane.db.models.base import Base, TimestampMixin, WorkspaceMixin, _now, _uuid
from core.config.enums import SimRunStatus


class SimRun(Base, TimestampMixin, WorkspaceMixin):
    """One press of "run N simulated calls"."""

    __tablename__ = "sim_runs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), nullable=False, index=True)
    #: The version of the agent that was tested, and its configuration then.
    agent_version: Mapped[int] = mapped_column(Integer, nullable=False)
    agent_config: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    status: Mapped[str] = mapped_column(
        String(16), default=SimRunStatus.QUEUED, server_default=SimRunStatus.QUEUED.value
    )
    #: What the verdicts are written in: ``en`` or ``hi``.
    owner_language: Mapped[str] = mapped_column(String(8), default="en", server_default="en")
    personas: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    total: Mapped[int] = mapped_column(Integer, nullable=False)
    passed: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    failed: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")
    #: A sentence of ours, e.g. that the budget ran out half way.
    error: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("ix_sim_runs_list", "workspace_id", "created_at"),)


class SimResult(Base, WorkspaceMixin):
    """One simulated call of a run."""

    __tablename__ = "sim_results"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    run_id: Mapped[str] = mapped_column(ForeignKey("sim_runs.id", ondelete="CASCADE"), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    persona: Mapped[str] = mapped_column(String(48), nullable=False)
    #: passed / failed / error.
    verdict: Mapped[str] = mapped_column(String(8), nullable=False)
    #: ``[{"check", "detail"}]`` of what went wrong.
    failures: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, server_default="[]")
    transcript: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, default=list, server_default="[]")
    metrics: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0, server_default="0")

    __table_args__ = (UniqueConstraint("run_id", "seq", name="uq_sim_result_seq"),)
