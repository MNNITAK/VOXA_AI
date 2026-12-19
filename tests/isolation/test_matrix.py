"""The isolation matrix: every mounted route, tried by the wrong user.

Generated from the app itself and ``registry.py``. A new route fails
:func:`test_every_route_is_accounted_for` until someone says how it is checked.
"""

from __future__ import annotations

import re
import uuid

import pytest
from sqlalchemy import select

from control_plane.api.planned import unbuilt_routes
from control_plane.api.registry import EXISTING_ROUTERS
from control_plane.db.models import Base
from control_plane.tenancy.guard import _FILTER_COLUMN
from tests.db import system_session
from tests.isolation.registry import (
    API,
    CANARY,
    PLANNED,
    PLANNED_WITHOUT_ID,
    RESOURCE_FACTORIES,
    built_without_id,
)

#: Signed-in routes without an id that cannot show or change another
#: workspace's rows because they read none. Say why.
NO_TENANT_DATA = {
    ("GET", f"{API}/me"): "the caller, checked in test_references.py",
    ("GET", f"{API}/briefs/presets"): "constants",
    ("GET", f"{API}/intent-batches/template"): "constants",
    ("POST", f"{API}/intent-batches/import"): "parses its own body",
    ("GET", f"{API}/webhooks/event-types"): "constants",
    ("GET", f"{API}/meta/enums"): "constants",
    ("GET", f"{API}/meta/languages"): "constants",
    ("GET", f"{API}/meta/defaults"): "constants",
    ("GET", f"{API}/meta/templates"): "constants",
    ("POST", f"{API}/meta/templates/{{id}}/build"): "the id names a built-in template",
    ("GET", f"{API}/meta/tools"): "constants",
    ("GET", f"{API}/meta/health"): "platform configuration",
    ("GET", f"{API}/providers"): "provider catalogue",
    ("GET", f"{API}/providers/recommended"): "constants",
    ("GET", f"{API}/providers/voices"): "the provider's voice list",
    ("POST", f"{API}/agents/preview-prompt"): "renders its own body",
    ("POST", f"{API}/calls/upload-csv"): "parses its own body",
    ("GET", f"{API}/connectors/{{id}}/oauth/start"): "the id names a catalogue entry; starts the caller's own sign-in",
}
#: Signed-in writes without an id in the path. Each takes ids in its body, or
#: acts on many rows, and has its own test.
TESTED_IN_REFERENCES = {
    ("POST", f"{API}/agents"),
    ("POST", f"{API}/calls"),
    ("POST", f"{API}/calls/web"),
    ("POST", f"{API}/calls/batch"),
    ("POST", f"{API}/calls/retry-failed"),
    ("POST", f"{API}/campaigns"),
    ("POST", f"{API}/briefs"),
    ("POST", f"{API}/briefs/bulk"),
    ("POST", f"{API}/webhooks"),
    # The id names a catalogue entry.
    ("POST", f"{API}/connectors/{{id}}/connect"),
    ("POST", f"{API}/connectors/{{id}}/test"),
    ("POST", f"{API}/connectors/oauth/complete"),
    ("PUT", f"{API}/tool-policies"),
    # test_compliance.py
    ("POST", f"{API}/compliance/dnc"),
    ("POST", f"{API}/compliance/check"),
    # test_intent_batches.py
    ("POST", f"{API}/intent-batches"),
    # test_call_me.py
    ("POST", f"{API}/personal/call-me"),
}
TESTED_IN_STREAMS = {("POST", f"{API}/monitor/tickets")}

#: Routes whose class enters no scope by itself (``H``, ``public``, ``ws``), so
#: nothing above applies to them. Say what keeps tenants apart.
NO_SCOPE = {
    ("GET", f"{API}/public/meta/languages"): "constants",
    ("POST", f"{API}/hooks/razorpay/{{id}}"): "the account whose secret signed it names the workspace; "
    "test_connector_adapters.py",
    ("POST", f"{API}/hooks/telegram"): "a one-time code names the account; test_connector_adapters.py",
    ("WS", f"{API}/monitor/stream"): "the ticket names the workspace; test_streams.py",
    ("WS", "/internal/v1/monitor/ingest"): "the call's row names the workspace; test_streams.py",
}
#: ``A`` and ``S`` run in a system scope: test_admin_routes_are_closed_to_users
#: below, and the service token and call token tests in tests/test_access.py.
KNOWN_CLASSES = {"U", "A", "S", "H", "public", "ws"}


def _routes(auth: str) -> set[tuple[str, str, tuple[str, ...]]]:
    """``(method, path with {id}, parameter names)`` of every mounted route."""
    found = set()
    for mounted in EXISTING_ROUTERS.values():
        if mounted.auth != auth:
            continue
        for route in mounted.router.routes:
            path = mounted.prefix + route.path
            names = tuple(re.findall(r"{(\w+)", path))
            for method in getattr(route, "methods", None) or {"WS"}:
                found.add((method, re.sub(r"{[^}]+}", "{id}", path), names))
    return found


def test_every_route_is_accounted_for():
    """A route nobody registered is a route nobody checked."""
    registered = {
        (method, re.sub(r"{[^}]+}", "{id}", path.split("?")[0]))
        for r in RESOURCE_FACTORIES.values()
        for method, path in r.routes
    }
    listed = {("GET", u.split("?")[0]) for r in RESOURCE_FACTORIES.values() for u in r.listings}
    params = {name for r in RESOURCE_FACTORIES.values() for name in r.path_params}
    mounted = _routes("U")

    known = registered | listed | set(NO_TENANT_DATA) | TESTED_IN_REFERENCES | TESTED_IN_STREAMS
    known |= built_without_id()
    missing = {(method, path) for method, path, _ in mounted} - known
    assert not missing, f"register these in tests/isolation/registry.py: {sorted(missing)}"
    assert not known - {(m, p) for m, p, _ in mounted}, "these routes no longer exist"

    for method, path, names in mounted:
        if (method, path) not in NO_TENANT_DATA:
            assert set(names) <= params, f"no factory provides {names} of {method} {path}"


def test_every_planned_route_is_accounted_for():
    """So that a feature finds its checks waiting when it mounts a route."""
    planned = {(m, re.sub(r"{[^}]+}", "{id}", p)) for m, p in unbuilt_routes()}
    known = set(PLANNED_WITHOUT_ID)
    for resource in PLANNED.values():
        known |= set(resource.routes) | {("GET", u.split("?")[0]) for u in resource.listings}
    assert not planned - known, "add these to tests/isolation/resources"


@pytest.mark.parametrize("name", PLANNED)
async def test_planned_resources_can_be_made(a, name):
    assert await PLANNED[name].factory(a)


def test_every_route_without_a_scope_is_explained():
    """``H``, ``public`` and ``ws`` routes would otherwise pass unseen."""
    classes = {m.auth for m in EXISTING_ROUTERS.values()}
    assert classes <= KNOWN_CLASSES, "a new auth class: decide how the matrix checks it"
    mounted = {(m, p) for auth in ("H", "public", "ws") for m, p, _ in _routes(auth)}
    assert not mounted - set(NO_SCOPE), "say in NO_SCOPE what keeps tenants apart"
    assert not set(NO_SCOPE) - mounted, "these routes no longer exist"


CASES = [
    pytest.param(name, method, path, id=f"{name}-{method}-{path.removeprefix(API)}")
    for name, resource in RESOURCE_FACTORIES.items()
    for method, path in resource.routes
]


async def _rows(workspace_id: str) -> dict[str, list]:
    """Everything a workspace has in the database."""
    found = {}
    async with system_session() as session:
        for table, column in _FILTER_COLUMN.items():
            if table != "users":
                t = Base.metadata.tables[table]
                rows = await session.execute(select(t).where(t.c[column] == workspace_id))
                found[table] = sorted(map(repr, rows))
    return found


@pytest.mark.parametrize("name,method,path", CASES)
async def test_another_users_id_is_a_404(a, b, name, method, path):
    resource = RESOURCE_FACTORIES[name]
    theirs = await resource.factory(a)
    body = resource.bodies.get((method, path))
    before = await _rows(a.workspace_id), await _rows(b.workspace_id)

    foreign = await b.request(method, resource.url(path, theirs), json=body)
    unknown_id = str(uuid.uuid4())
    unknown = await b.request(method, resource.url(path, unknown_id), json=body)

    assert foreign.status_code == 404, foreign.text
    # Not even a hint that the id exists somewhere.
    assert foreign.text.replace(theirs, "") == unknown.text.replace(unknown_id, "")
    assert (await _rows(a.workspace_id), await _rows(b.workspace_id)) == before

    # The owner does get through, so the 404 above was about who asked.
    assert (await a.request(method, resource.url(path, theirs), json=body)).status_code != 404


@pytest.mark.parametrize("name", RESOURCE_FACTORIES)
async def test_nothing_one_user_has_shows_in_anothers_listings(a, b, name):
    urls = sorted({u for r in RESOURCE_FACTORIES.values() for u in r.listings})
    mine = RESOURCE_FACTORIES[name].listings
    b_before = {u: (await b.get(u)).text for u in urls}
    a_before = {u: (await a.get(u)).text for u in mine}

    made = await RESOURCE_FACTORIES[name].factory(a)

    for url in urls:
        answer = await b.get(url)
        assert answer.status_code == 200, (url, answer.text)
        # Equal, not just free of the canary: counts, sums and averages leak too.
        assert answer.text == b_before[url], url
        assert CANARY not in answer.text and made not in answer.text
    for url in mine:
        assert (await a.get(url)).text != a_before[url], f"{url} does not show a {name}"


@pytest.mark.parametrize(
    "method,path", sorted((m, p) for m, p, _ in _routes("A")), ids=lambda v: v.removeprefix(API)
)
async def test_admin_routes_are_closed_to_users(a, method, path):
    assert (await a.request(method, path.format(id="x"), json={})).status_code == 403


@pytest.mark.parametrize("method,path", sorted((m, p) for m, p, _ in _routes("S")))
async def test_internal_routes_are_closed_to_users_and_admins(a, admin, method, path):
    for client in (a, admin):
        assert (await client.request(method, path.format(id="x"), json={})).status_code == 401
