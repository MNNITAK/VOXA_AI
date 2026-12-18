"""Declarative base, mixins and shared helpers for every model module."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, String
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

#: The workspace that held every row before tenancy existed. The admin claims it
#: after launch (ARCHITECTURE §16.3 step 5). It is **not** a fallback: tenant
#: models have no default ``workspace_id`` (A1), so a row that escapes scope
#: stamping fails NOT NULL instead of silently landing here.
DEFAULT_WORKSPACE_ID = "default"

#: Owns the shared DID and the platform "Voxa info" agent (migration 0007).
PLATFORM_WORKSPACE_ID = "platform"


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
    """Tenant key: ``workspace_id NOT NULL`` with **no default** (ARCHITECTURE A1).

    Every write must name its workspace. Today the call sites do so explicitly;
    from W0-T the tenancy guard's ``before_flush`` stamps it from the current
    :class:`~control_plane.tenancy.scope.Scope` and raises on a mismatch. A row
    that escapes both fails the NOT NULL constraint rather than landing in the
    ``default`` workspace (review finding 2).

    Not a ForeignKey: the column predates the constraint on tables that already
    hold rows, and isolation is enforced by the guard (a database constraint
    cannot stop a handler that forgets to filter). Composite indexes on tenant
    tables put ``workspace_id`` first.
    """

    workspace_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)


class PlatformMixin:
    """Marker for platform-wide tables that carry no ``workspace_id``.

    The tenancy guard (W0-T) leaves these unfiltered; they are written only in
    ``system_scope`` or by an admin on ``/admin/*``, and read across tenants
    only through ``platform_read()`` (ARCHITECTURE §2.2).
    """

    __platform_table__ = True
