"""Every route that is agreed, built or not (§15.3). Prints the OpenAPI schema with them:

    python -m control_plane.api.planned > /tmp/planned.json

Not committed and not served: ``/openapi.json`` shows what there is.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import FastAPI

from control_plane.api import builder, knowledge, leads, personal, reminders
from control_plane.api.registry import API_PREFIX, mount_routers
from control_plane.api.unbuilt import is_unbuilt

#: The routers of the features in progress, by workstream.
ROUTERS = {
    "P1": personal.router,
    "P3": reminders.router,
    "B1": knowledge.router,
    "B2": builder.router,
    "B3": leads.router,
}


def unbuilt_routes() -> set[tuple[str, str]]:
    """``(method, path)``."""
    return {
        (method, API_PREFIX + route.path)
        for router in ROUTERS.values()
        for route in router.routes
        if is_unbuilt(route)
        for method in route.methods
    }


def schema() -> dict[str, Any]:
    app = FastAPI(title="Voxa AI, with what is planned", version="planned")
    for router in ROUTERS.values():
        app.include_router(router, prefix=API_PREFIX)
    mount_routers(app)
    found = app.openapi()
    for method, path in unbuilt_routes():
        found["paths"][path][method.lower()]["x-unbuilt"] = True
    return found


if __name__ == "__main__":
    print(json.dumps(schema(), indent=2))
