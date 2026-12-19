"""Declarative base, mixins and shared helpers for every model module."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import DateTime, String
from sqlalchemy.dialects import postgresql as postgresql_dialect
from sqlalchemy.types import UserDefinedType
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

#: The workspace that held every row before tenancy existed. The admin claims it
#: after launch (ARCHITECTURE §16.3 step 7). It is **not** a fallback: tenant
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


class OptionalWorkspaceMixin:
    """Marker for system tables whose rows *may* belong to a workspace (``events``, ``jobs``).

    ``workspace_id`` is NULL only on platform rows. These tables hold tenant
    data, so the tenancy guard (W0-T) **must** handle this mixin as well as
    :class:`WorkspaceMixin`:

    * in a tenant scope, filter on ``workspace_id == scope.workspace_id`` -
      NULL rows never match, so they are never visible to a tenant;
    * in a tenant scope, stamp new rows and reject a missing or foreign
      ``workspace_id``;
    * rows with a NULL ``workspace_id`` are written only in a system scope.

    Every mapped table carries exactly one of the three markers, or is listed
    by name in ``tests/test_contracts.py``.
    """

    workspace_id: Mapped[str | None] = mapped_column(String(36), nullable=True)


class PlatformMixin:
    """Marker for platform-wide tables that carry no ``workspace_id``.

    The tenancy guard (W0-T) leaves these unfiltered: a tenant scope may read
    them, so they must hold nothing about any one tenant. The exceptions are in
    ``_CROSS_TENANT`` in ``tenancy/guard.py`` (``platform_dnc``,
    ``pin_attempts``, ``rate_limits``): readable only inside ``platform_read()``
    or ``system_scope``. Add a table like them there. They are written only in ``system_scope``
    (ARCHITECTURE §2.2).
    """

    __platform_table__ = True


class Vector(UserDefinedType):
    """pgvector ``vector(n)`` column (extension created in migration 0013).

    A minimal type instead of the ``pgvector`` package: the control plane
    stores and queries embeddings (the ``embedder`` service computes them), and
    the bind/result processors below are all that requires. Values are lists of
    floats on the Python side and the ``[x,y,…]`` text form on the wire.
    """

    cache_ok = True

    def __init__(self, dim: int | None = None) -> None:
        self.dim = dim

    def get_col_spec(self, **kw: object) -> str:
        return "VECTOR" if self.dim is None else f"VECTOR({self.dim})"

    def bind_processor(self, dialect):  # noqa: ANN001, ANN201
        def process(value):  # noqa: ANN001, ANN202
            if value is None or isinstance(value, str):
                return value
            return "[" + ",".join(repr(float(x)) for x in value) + "]"

        return process

    def result_processor(self, dialect, coltype):  # noqa: ANN001, ANN201
        def process(value):  # noqa: ANN001, ANN202
            if value is None or not isinstance(value, str):
                return value
            return [float(x) for x in value.strip("[]").split(",") if x]

        return process


# Let reflection (alembic check) recognise the column type.
postgresql_dialect.base.ischema_names["vector"] = Vector
