"""The ORM isolation guard (ARCHITECTURE §2.2). Interface frozen in W0-1; implemented by W0-T.

Contract:

* ``do_orm_execute``: SELECT/UPDATE/DELETE on any ``WorkspaceMixin`` model get
  ``with_loader_criteria(WorkspaceMixin, workspace_id == scope.workspace_id,
  include_aliases=True)``. INSERT statements (Core ``insert(Model)``,
  ``on_conflict_do_*``) are inspected: a row whose ``workspace_id`` is missing
  or differs from the scope raises :class:`CrossTenantWrite`. Under
  ``platform_read()`` any non-SELECT raises. No scope at all raises
  :class:`~control_plane.tenancy.scope.ScopeMissing`.
* The same criteria, INSERT inspection and stamping apply to
  ``OptionalWorkspaceMixin`` (``events``, ``jobs``). Its filter is the same
  plain equality, so a tenant scope never sees a NULL-workspace platform row;
  only a system scope reads or writes those.
* ``before_flush``: stamps ``workspace_id`` on new ``WorkspaceMixin`` objects
  from the scope and raises on a mismatch. (The column has no default, so a
  row that escapes stamping fails NOT NULL - finding 2.)
* ``PlatformMixin`` tables are unfiltered and writable only in a system scope
  or by an admin on ``/admin/*``.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncEngine
from sqlalchemy.orm import sessionmaker


class CrossTenantWrite(RuntimeError):
    """A write named a workspace other than the current scope's."""


def install_guard(session_factory: sessionmaker, engine: AsyncEngine | None = None) -> None:
    """Register the ``do_orm_execute`` and ``before_flush`` listeners. W0-T."""
    raise NotImplementedError("the tenancy guard is implemented by W0-T (feat/w0-tenancy)")
