"""Keeps one request's scope out of every other request."""

from __future__ import annotations

from typing import Any

from control_plane.tenancy.scope import Scope, SystemScope, current


class ScopeMiddleware:
    """Start every request and WebSocket with no scope, and drop it at the end.

    Request dependencies call :func:`enter_scope`, which has no matching exit:
    the scope has to outlive the dependency, because the session commits after
    the handler returns and that flush is checked too. This is the exit. Pure
    ASGI on purpose - ``BaseHTTPMiddleware`` runs the app in another task.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        token = current.set(None)
        try:
            await self.app(scope, receive, send)
        finally:
            current.reset(token)


def enter_scope(scope: Scope | SystemScope) -> None:
    """Set the scope for the rest of this request. Elsewhere use ``with_scope``."""
    current.set(scope)
