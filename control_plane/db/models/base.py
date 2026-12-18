"""Declarative base, mixins and shared helpers for every model module."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

#: Every customer shares one deployment, so every tenant-owned row carries a
#: workspace. Rows that predate workspaces - and rows created by scripts that
#: do not care - land here, which keeps existing installs working unchanged.
DEFAULT_WORKSPACE_ID = "default"


def _uuid() -> str:
    return str(uuid.uuid4())


def _now() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=_now, onupdate=_now
    )


class WorkspaceMixin:
    """Tenant key.

    Not a ForeignKey: the column is added to tables that already hold rows, and
    SQLite cannot add a constrained column via ALTER. The scoping guarantee is
    enforced in the query layer (:mod:`control_plane.api.deps`), which is where
    it has to live anyway - a database constraint cannot stop a handler that
    simply forgets to filter.
    """

    workspace_id: Mapped[str] = mapped_column(
        String(36), default=DEFAULT_WORKSPACE_ID, nullable=False, index=True
    )
