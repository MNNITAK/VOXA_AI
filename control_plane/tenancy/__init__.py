"""Tenancy: scope, guard, scoped queries, platform reads (ARCHITECTURE §2.2, A1).

Skeleton frozen in W0-1; W0-T installs the guard and moves every router onto
:class:`~control_plane.tenancy.scope.Scope`. ``platform_read`` is not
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
