"""``platform_read()``: the only door to cross-workspace reads (ARCHITECTURE §2.2, §6.2).

Nested inside a tenant or system scope, it lifts the tenant filter for
**reads** of platform-wide tables and cross-workspace aggregates (platform
DNC, per-phone frequency caps, global pools). Under it the guard rejects any
non-SELECT statement.

Only the modules in :data:`ALLOWED_MODULES` may import it; an AST test
(``tests/isolation/test_guard.py``) enforces that.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from control_plane.tenancy.scope import get_scope

#: Module prefixes allowed to import :func:`platform_read` (§1.3).
ALLOWED_MODULES: tuple[str, ...] = (
    "control_plane.compliance",
    "control_plane.compliance.costguard",
)

_active: ContextVar[bool] = ContextVar("voxa_platform_read", default=False)


@contextmanager
def platform_read() -> Iterator[None]:
    """Mark the enclosed statements as platform-wide reads. Requires an enclosing scope."""
    get_scope()  # raises ScopeMissing outside any scope
    token = _active.set(True)
    try:
        yield
    finally:
        _active.reset(token)


def in_platform_read() -> bool:
    """Read by the guard: True inside :func:`platform_read`."""
    return _active.get()
