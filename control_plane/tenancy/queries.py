"""Scoped lookups (ARCHITECTURE §2.2, §4).

``get_scoped`` is how routes and services resolve an id taken from a client:
another workspace's id is indistinguishable from a missing one (404), never a
link. ``session.get`` is lint-banned in ``api/`` once W0-T lands.
"""

from __future__ import annotations

from typing import TypeVar

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import WorkspaceMixin
from control_plane.tenancy.scope import require_tenant_scope

M = TypeVar("M", bound=WorkspaceMixin)


async def get_scoped(session: AsyncSession, model: type[M], obj_id: str) -> M | None:
    """The row with ``obj_id`` in the current tenant scope, or None.

    Filters explicitly rather than relying on the guard, so it is correct
    before and after W0-T installs it.
    """
    scope = require_tenant_scope()
    stmt = select(model).where(
        model.id == obj_id,  # type: ignore[attr-defined]
        model.workspace_id == scope.workspace_id,
    )
    return (await session.execute(stmt)).scalar_one_or_none()
