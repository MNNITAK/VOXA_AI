"""Router registry: the one place routers are mounted (ARCHITECTURE §12, §15.1).

``main.py`` calls :func:`mount_routers` and nothing else, so a workstream
adding a router edits only this file's tables and never ``main.py``.

* :data:`EXISTING_ROUTERS` - today's routers, and the built part of the routers
  that are being built (``built(...)``, :mod:`control_plane.api.unbuilt`).
* :data:`PLANNED_ROUTERS` - routers of §12 that nobody has specified yet. Each is a
  catch-all stub that answers **501 Not Implemented** under its prefixes, so
  clients and route-enumeration tests see the final surface now. A workstream
  replaces a stub by moving its entry from ``PLANNED_ROUTERS`` to
  ``EXISTING_ROUTERS``.

Authentication is attached here, per row, from its ``auth`` class. The default
is "signed-in user", so a new router is closed until its row says otherwise.

The same dependency enters the tenancy scope, so a handler needs no filtering of
its own. A row without one (``H``, ``public``, ``ws``) has **no** scope: its
queries raise ``ScopeMissing`` until the handler has worked out whose request it
is and entered ``with_scope``. ``tests/isolation`` fails for any mounted route
it has not been told how to check.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse

from control_plane.api import (
    agents,
    analytics,
    briefs,
    builder,
    business,
    calls,
    campaigns,
    compliance,
    connector_tools,
    connectors,
    contacts,
    credentials,
    hooks,
    intents,
    internal,
    knowledge,
    lead_actions,
    leads,
    me,
    meta,
    monitor,
    numbers,
    open_line,
    personal,
    providers,
    public,
    reminder_calls,
    reminders,
    vad,
    webhooks,
)
from control_plane.api.deps import require_platform_admin, require_service_token, resolve_scope
from control_plane.api.unbuilt import built

API_PREFIX = "/api/v1"
ADMIN_PREFIX = f"{API_PREFIX}/admin"
INTERNAL_PREFIX = "/internal/v1"

#: What each auth class of §12 requires before a handler runs.
_AUTH: dict[str, list[Any]] = {
    "U": [Depends(resolve_scope)],  # the caller's workspace
    "A": [Depends(require_platform_admin)],  # system scope: every workspace
    "S": [Depends(require_service_token)],  # system scope, or the call's (WorkerCall)
    # Signed hook: the handler verifies the sender's signature.
    "H": [],
    # Public on purpose. Listed in §9.2 and pinned by tests/test_access.py.
    "public": [],
    # WebSocket: the handler checks the credential before accepting.
    "ws": [],
}


@dataclass(frozen=True)
class Mounted:
    router: APIRouter
    auth: str = "U"
    prefix: str = API_PREFIX


#: Order matters only for overlapping paths; it is today's order from main.py.
EXISTING_ROUTERS: dict[str, Mounted] = {
    "meta": Mounted(meta.router),
    "agents": Mounted(agents.router),
    "me": Mounted(me.router),
    "calls": Mounted(calls.router),
    "contacts": Mounted(contacts.router),
    "numbers": Mounted(numbers.router),
    "campaigns": Mounted(campaigns.router),
    "providers": Mounted(providers.router),
    "analytics": Mounted(analytics.router),
    # Mounted under the same /calls prefix as the call router: a VAD trace is
    # a property of a call, not a separate resource.
    "vad": Mounted(vad.router),
    "monitor": Mounted(monitor.router),
    "monitor_stream": Mounted(monitor.stream_router, auth="ws"),
    "admin_credentials": Mounted(credentials.router, auth="A", prefix=ADMIN_PREFIX),
    "admin_providers": Mounted(providers.admin_router, auth="A", prefix=ADMIN_PREFIX),
    "admin_numbers": Mounted(numbers.admin_router, auth="A", prefix=ADMIN_PREFIX),
    "admin_open_line": Mounted(open_line.router, auth="A", prefix=ADMIN_PREFIX),
    "compliance": Mounted(compliance.router),
    "admin_compliance": Mounted(compliance.admin_router, auth="A", prefix=ADMIN_PREFIX),
    "internal_compliance": Mounted(compliance.internal_router, auth="S", prefix=INTERNAL_PREFIX),
    "admin_events": Mounted(webhooks.admin_router, auth="A", prefix=ADMIN_PREFIX),
    "briefs": Mounted(briefs.router),
    "intent_batches": Mounted(intents.router),
    "webhooks": Mounted(webhooks.router),
    "events": Mounted(webhooks.events_router),
    "public": Mounted(public.router, auth="public"),
    "connectors": Mounted(connectors.router),
    # Features in progress (§15.3). Their routes appear here as they are built.
    "personal": Mounted(built(personal.router)),
    "reminders": Mounted(built(reminders.router)),
    "knowledge": Mounted(built(knowledge.router)),
    "builder": Mounted(built(builder.router)),
    "leads": Mounted(built(leads.router)),
    "lead_actions": Mounted(lead_actions.router),
    "business": Mounted(business.router),
    "hooks": Mounted(hooks.router, auth="H"),
    "internal": Mounted(internal.router, auth="S", prefix=INTERNAL_PREFIX),
    "internal_tools": Mounted(connector_tools.router, auth="S", prefix=INTERNAL_PREFIX),
    "internal_reminders": Mounted(reminder_calls.router, auth="S", prefix=INTERNAL_PREFIX),
    "internal_ingest": Mounted(internal.ingest_router, auth="ws", prefix=INTERNAL_PREFIX),
}


@dataclass(frozen=True)
class Planned:
    #: Path prefixes (relative to ``mount``) the stub claims.
    paths: tuple[str, ...]
    #: Workstream that replaces the stub.
    owner: str
    mount: str = API_PREFIX
    #: Auth class, a key of :data:`_AUTH`.
    auth: str = "U"
    notes: tuple[str, ...] = field(default=())


PLANNED_ROUTERS: dict[str, Planned] = {
    # GET /me exists; approval requests, export and deletion do not yet.
    "account": Planned(("/me", "/account"), owner="unassigned"),
    "admin": Planned(("/admin",), owner="F1", auth="A"),
    # The rest of /internal/v1; what exists is mounted first and wins.
    "internal_rest": Planned(
        ("/credentials", "/calls", "/numbers", "/optout", "/worker", "/monitor"),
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
            dependencies=_AUTH[mounted.auth],
        )
    for name, planned in PLANNED_ROUTERS.items():
        app.include_router(
            _stub_router(name, planned), prefix=planned.mount, dependencies=_AUTH[planned.auth]
        )
