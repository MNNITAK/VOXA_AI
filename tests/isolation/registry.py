"""The growing isolation registry (ARCHITECTURE §2.2, finding 10). Skeleton from W0-1.

``RESOURCE_FACTORIES`` maps a resource name to how the matrix creates one as
a given user and which routes take its id. The generated matrix (W0-T) then
checks, for every registered route, that user B holding user A's id gets a
404 and that A's rows never appear in B's lists, exports or streams.

**Every PR that adds a tenant resource registers it here.** W0-T registers the
existing ones (agent, number, call, contact, campaign, vad trace) and adds the
test that fails when a router path parameter has no factory.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from httpx import AsyncClient

#: ``async factory(client_as_user) -> id`` of a freshly created resource.
Factory = Callable[["AsyncClient"], Awaitable[str]]


@dataclass(frozen=True)
class Resource:
    factory: Factory
    #: Routes taking this resource's id, e.g. ``("GET", "/api/v1/agents/{id}")``.
    #: The placeholder is always ``{id}``.
    routes: tuple[tuple[str, str], ...]
    #: List/export/stream endpoints that must never show another workspace's rows.
    listings: tuple[str, ...] = field(default=())
    #: Path-parameter names (as in the router) this resource satisfies, e.g. ``agent_id``.
    path_params: tuple[str, ...] = field(default=())


RESOURCE_FACTORIES: dict[str, Resource] = {}


def register(name: str, resource: Resource) -> None:
    if name in RESOURCE_FACTORIES:
        raise ValueError(f"isolation resource {name!r} registered twice")
    RESOURCE_FACTORIES[name] = resource
