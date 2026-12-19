"""Tenancy: scope, guard, scoped queries, platform reads (ARCHITECTURE §2.2, A1).

Nothing touches a tenant table without a scope: ``control_plane.db.session``
installs the guard on the only session factory there is. ``platform_read`` is not
re-exported here on purpose: only allow-listed modules may import it.
"""

from control_plane.tenancy.scope import (
    Scope,
    ScopeMissing,
    SystemScope,
    current,
    get_scope,
    require_tenant_scope,
    system_scope,
    with_scope,
)

__all__ = [
    "Scope",
    "ScopeMissing",
    "SystemScope",
    "current",
    "get_scope",
    "require_tenant_scope",
    "system_scope",
    "with_scope",
]
