"""The request/job scope: one ContextVar, the single source of truth (ARCHITECTURE §2.2, A1).

* :class:`Scope` - a signed-in user acting in their workspace. Set by the
  request dependency; ``session.info`` is never consulted.
* :class:`SystemScope` - scheduler loops, internal routes, sign-in, admin routes,
  scripts. It is **unfiltered**: use it to find a row, then :func:`with_scope`
  to re-enter that row's workspace before working on it (every handler does
  this, A9). New modules that enter it are listed, with the reason, in
  ``tests/isolation/test_guard.py``.

A task started with ``asyncio.create_task`` copies the scope it was started in
and keeps it. Start long-lived loops outside any request, and let them enter
their own scope per row.

Do not ``yield`` from an async generator inside ``with system_scope(...)`` (or
``with_scope``): the generator shares its consumer's context, so the consumer's
loop body runs in that scope too, and keeps it after a ``break``. Collect the
rows first, leave the scope, then yield. A pytest fixture or FastAPI dependency
that yields has the same problem; request scopes are reset by
``tenancy.middleware``.

The guard (:mod:`control_plane.tenancy.guard`) reads :data:`current` on every
statement and fails closed with :class:`ScopeMissing`.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass(frozen=True)
class Scope:
    workspace_id: str
    user_id: str | None = None
    #: Platform admin. Grants nothing outside ``/admin/*`` routes (§2.2).
    is_admin: bool = False


@dataclass(frozen=True)
class SystemScope:
    #: Why this code runs unscoped, e.g. ``scheduler.dial_loop``. For the reader and for
    #: error messages; nothing logs or audits it.
    reason: str


class ScopeMissing(RuntimeError):
    """A tenant statement ran with no scope set. Always a bug; never caught to fall back."""


#: The scope of the current task. Context-local, so concurrent requests and
#: scheduler tasks never see each other's scope.
current: ContextVar[Scope | SystemScope | None] = ContextVar("voxa_scope", default=None)


def get_scope() -> Scope | SystemScope:
    scope = current.get()
    if scope is None:
        raise ScopeMissing("no tenant or system scope is set")
    return scope


def require_tenant_scope() -> Scope:
    """The current tenant scope; raises inside a bare system scope."""
    scope = get_scope()
    if not isinstance(scope, Scope):
        raise ScopeMissing(f"tenant scope required, running in system scope ({scope.reason})")
    return scope


@contextmanager
def with_scope(workspace_id: str, *, user_id: str | None = None, is_admin: bool = False) -> Iterator[Scope]:
    """Enter a tenant scope (used by jobs to re-enter the scope of the row they process).

    ``user_id`` is not looked up here. The guard compares it with the workspace's
    owner on use: a user who does not own the workspace reads no ``users`` row and
    cannot be written into a ``user_id`` column.
    """
    scope = Scope(workspace_id=workspace_id, user_id=user_id, is_admin=is_admin)
    token = current.set(scope)
    try:
        yield scope
    finally:
        current.reset(token)


@contextmanager
def system_scope(reason: str) -> Iterator[SystemScope]:
    """Enter a system scope for platform work (scheduler, internal routes, migrations)."""
    scope = SystemScope(reason=reason)
    token = current.set(scope)
    try:
        yield scope
    finally:
        current.reset(token)
