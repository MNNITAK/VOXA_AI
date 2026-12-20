"""Scoped lookups (ARCHITECTURE §2.2, §4).

``get_scoped`` is how routes and services resolve an id taken from a client:
another workspace's id is indistinguishable from a missing one (404), never a
link. ``session.get`` is lint-banned in ``api/``.
"""

from __future__ import annotations

from typing import TypeVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Base, WorkspaceMixin
from control_plane.tenancy.scope import ScopeMissing, SystemScope, get_scope, require_tenant_scope

M = TypeVar("M", bound=WorkspaceMixin)
AnyModel = TypeVar("AnyModel", bound=Base)


class NotFound(LookupError):
    """No such row in this workspace. The API answers 404 (``main.py``).

    Deliberately not a ``ValueError``: the call routes turn those into 400, and
    a foreign id must look exactly like a missing one everywhere.
    """


async def get_scoped(
    session: AsyncSession, model: type[M], obj_id: str, *, for_update: bool = False
) -> M | None:
    """The row with ``obj_id`` in the current tenant scope, or None.

    Filters explicitly as well as through the guard, so it fails closed in a
    bare system scope, where the guard does not filter.
    """
    scope = require_tenant_scope()
    stmt = select(model).where(
        model.id == obj_id,  # type: ignore[attr-defined]
        model.workspace_id == scope.workspace_id,
    )
    if for_update:
        stmt = stmt.with_for_update().execution_options(populate_existing=True)
    return (await session.execute(stmt)).scalar_one_or_none()


async def require_scoped(
    session: AsyncSession, model: type[M], obj_id: str, *, for_update: bool = False
) -> M:
    """:func:`get_scoped`, raising :class:`NotFound` (404) instead of returning None."""
    row = await get_scoped(session, model, obj_id, for_update=for_update)
    if row is None:
        raise NotFound(f"{model.__name__.lower()} {obj_id} not found")
    return row


def tenant_key(key: str) -> str:
    """``key`` made the current workspace's own, for a column that is unique across
    the platform (``jobs.idempotency_key``). The guard refuses one without it."""
    scope = get_scope()
    owner = "platform" if isinstance(scope, SystemScope) else scope.workspace_id
    return f"{owner}:{key}"


async def locate(session: AsyncSession, model: type[AnyModel], obj_id: str) -> AnyModel | None:
    """A row of any workspace, for system code that knows only its id.

    Needs ``system_scope``. Enter ``with_scope(row.workspace_id)`` before doing
    anything with the row.
    """
    if not isinstance(get_scope(), SystemScope):
        raise ScopeMissing("locate() needs a system scope; use get_scoped() in a tenant scope")
    stmt = select(model).where(model.id == obj_id)  # type: ignore[attr-defined]
    return (await session.execute(stmt)).scalar_one_or_none()
