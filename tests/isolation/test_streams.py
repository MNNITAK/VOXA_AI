"""Live events reach the dashboards of the call's own workspace and no other."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from control_plane.api.internal import _handle_ingest
from control_plane.api.monitor import hub
from control_plane.main import app
from control_plane.tenancy import current
from tests.isolation.registry import API, create_call

pytestmark = pytest.mark.usefixtures("_database")


def _drain(queue) -> list[dict]:
    return [queue.get_nowait() for _ in range(queue.qsize())]


async def test_events_go_to_the_calls_workspace_only(a, b):
    call = await create_call(a)
    mine, theirs = await hub.subscribe(a.workspace_id), await hub.subscribe(b.workspace_id)
    try:
        assert [c["call_id"] for c in _drain(mine)[0]["calls"]] == [call]
        assert _drain(theirs)[0]["calls"] == []

        # A worker naming another workspace changes nothing: the call's row decides.
        for kind in ("event", "snapshot", "vad"):
            await _handle_ingest(
                {"type": kind, "call_id": call, kind: {"x": 1}, "workspace_id": b.workspace_id}
            )
        await hub.end_call(call, {}, workspace_id=a.workspace_id)
        assert [m["type"] for m in _drain(mine)] == ["event", "snapshot", "vad", "call_ended"]
        assert _drain(theirs) == []
    finally:
        await hub.unsubscribe(mine)
        await hub.unsubscribe(theirs)
    assert current.get() is None


async def test_events_for_an_unknown_call_are_dropped(a):
    await _handle_ingest({"type": "snapshot", "call_id": "nowhere", "snapshot": {"x": 1}})
    assert hub.workspace_of("nowhere") is None


async def test_the_stream_shows_the_ticket_holders_workspace(a, b, admin):
    import asyncio

    call = await create_call(a)
    tickets = {}
    for name, client in (("a", a), ("b", b), ("admin", admin)):
        tickets[name] = (await client.post(f"{API}/monitor/tickets")).json()["ticket"]

    def first(ticket: str) -> list[str]:
        with TestClient(app).websocket_connect(f"{API}/monitor/stream?ticket={ticket}") as ws:
            return [c["call_id"] for c in ws.receive_json()["calls"]]

    seen = {name: await asyncio.to_thread(first, ticket) for name, ticket in tickets.items()}
    # An admin watches their own calls, like everyone else.
    assert seen == {"a": [call], "b": [], "admin": []}
