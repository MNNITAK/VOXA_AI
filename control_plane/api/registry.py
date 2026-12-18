"""Router registry: the one place routers are mounted (ARCHITECTURE §12, §15.1).

``main.py`` calls :func:`mount_routers` and nothing else, so a workstream
adding a router edits only this file's tables and never ``main.py``.

* :data:`EXISTING_ROUTERS` - today's routers, mounted exactly as before.
* :data:`PLANNED_ROUTERS` - every router of §12 not yet built. Each is a
  catch-all stub that answers **501 Not Implemented** under its prefixes, so
  clients and route-enumeration tests see the final surface now. A workstream
  replaces a stub by moving its entry from ``PLANNED_ROUTERS`` to
  ``EXISTING_ROUTERS`` (W0-T then re-wires auth for every row).
"""

from __future__ import annotations

from dataclasses import dataclass, field

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from control_plane.api import (
    agents,
    analytics,
    calls,
    campaigns,
    contacts,
    credentials,
    meta,
    monitor,
    numbers,
    providers,
    vad,
)
from control_plane.api.deps import require_api_key

API_PREFIX = "/api/v1"
INTERNAL_PREFIX = "/internal/v1"

# Every router is behind the API-key dependency, which is a no-op until
# API_KEY is configured. WebSocket routes authenticate via query parameter
# instead, since browsers cannot set headers on a WebSocket handshake.
_protected = [Depends(require_api_key)]


@dataclass(frozen=True)
class Mounted:
    router: APIRouter
    protected: bool = True
    prefix: str = API_PREFIX


#: Order matters only for overlapping paths; it is today's order from main.py.
EXISTING_ROUTERS: dict[str, Mounted] = {
    "meta": Mounted(meta.router, protected=False),
    "agents": Mounted(agents.router),
    "credentials": Mounted(credentials.router),
    "calls": Mounted(calls.router),
    "contacts": Mounted(contacts.router),
    "numbers": Mounted(numbers.router),
    "campaigns": Mounted(campaigns.router),
    "providers": Mounted(providers.router),
    "analytics": Mounted(analytics.router),
    # Mounted under the same /calls prefix as the call router: a VAD trace is
    # a property of a call, not a separate resource.
    "vad": Mounted(vad.router),
    "monitor": Mounted(monitor.router, protected=False),
}


@dataclass(frozen=True)
class Planned:
    #: Path prefixes (relative to ``mount``) the stub claims.
    paths: tuple[str, ...]
    #: Workstream that replaces the stub.
    owner: str
    mount: str = API_PREFIX
    #: Auth class from §12: U user, A admin, S service, H signed hook.
    auth: str = "U"
    notes: tuple[str, ...] = field(default=())


PLANNED_ROUTERS: dict[str, Planned] = {
    "me": Planned(("/me", "/account"), owner="W0-T"),
    "briefs": Planned(("/briefs",), owner="F5"),
    "compliance": Planned(("/compliance", "/usage"), owner="F3"),
    "connectors": Planned(("/connectors", "/tool-policies", "/tool-audit"), owner="F4a"),
    "webhooks": Planned(("/webhooks", "/events"), owner="F5"),
    "personal": Planned(("/personal",), owner="P1"),
    "leads": Planned(("/leads",), owner="C2"),
    "knowledge": Planned(("/knowledge", "/builder"), owner="C2"),
    "admin": Planned(("/admin",), owner="F1", auth="A"),
    "hooks": Planned(("/hooks",), owner="F4a", auth="H"),
    "internal": Planned(
        ("/credentials", "/calls", "/numbers", "/tools", "/optout", "/worker", "/monitor"),
        owner="W0-3",
        mount=INTERNAL_PREFIX,
        auth="S",
    ),
}

_STUB_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]


def _stub_router(name: str, planned: Planned) -> APIRouter:
    router = APIRouter(tags=[f"planned:{name}"])

    async def not_implemented(request: Request) -> JSONResponse:
        return JSONResponse(
            status_code=501,
            content={
                "detail": "not implemented",
                "router": name,
                "owner": planned.owner,
                "path": request.url.path,
            },
        )

    for path in planned.paths:
        for suffix in ("", "/{rest:path}"):
            router.add_api_route(
                path + suffix,
                not_implemented,
                methods=_STUB_METHODS,
                include_in_schema=False,
                name=f"planned_{name}{path.replace('/', '_').replace('-', '_')}{'_any' if suffix else ''}",
            )
    return router


def mount_routers(app: FastAPI) -> None:
    """Mount every existing router, then the 501 stubs for planned ones."""
    for mounted in EXISTING_ROUTERS.values():
        app.include_router(
            mounted.router,
            prefix=mounted.prefix,
            dependencies=_protected if mounted.protected else None,
        )
    for name, planned in PLANNED_ROUTERS.items():
        app.include_router(_stub_router(name, planned), prefix=planned.mount)
