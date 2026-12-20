"""Routes that are agreed but not built (§15.3).

A feature's routes are declared with their schemas before anybody writes them, so
that others can build against them. Until :func:`unbuilt` is taken off an endpoint
it is not mounted: it answers 404 like any unknown path and is missing from
``/openapi.json``. ``python -m control_plane.api.planned`` prints the whole plan.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, NoReturn, TypeVar

from fastapi import APIRouter

F = TypeVar("F", bound=Callable[..., Any])
_MARK = "__unbuilt__"


def unbuilt(endpoint: F) -> F:
    """Goes under the route decorator."""
    setattr(endpoint, _MARK, True)
    return endpoint


def is_unbuilt(route: Any) -> bool:
    return getattr(getattr(route, "endpoint", None), _MARK, False)


def built(router: APIRouter) -> APIRouter:
    """The router without its unbuilt routes. ``api/registry.py`` mounts this one."""
    kept = APIRouter()
    kept.routes.extend(route for route in router.routes if not is_unbuilt(route))
    return kept


def todo() -> NoReturn:
    """The body of an unbuilt endpoint."""
    raise NotImplementedError
