"""Live events reach the dashboards of the call's own workspace and no other."""

from __future__ import annotations

import asyncio
import contextlib
import threading

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from control_plane.api import monitor
from control_plane.api.internal import _handle_ingest
from control_plane.api.monitor import hub
from control_plane.db.models import User, Workspace
from control_plane.main import app
from control_plane.tenancy import current
from tests.db import system_session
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


@pytest.mark.parametrize("model", [User, Workspace])
async def test_disabling_an_account_ends_its_stream_and_tickets(a, b, model, monkeypatch):
    monkeypatch.setattr(monitor, "PING_INTERVAL_S", 0.05)

    async def ticket(client) -> str:
        return (await client.post(f"{API}/monitor/tickets")).json()["ticket"]

    unused, opened, other = await ticket(a), await ticket(a), await ticket(b)

    def disable() -> None:
        async def run() -> None:
            async with system_session() as session:
                row_id = a.user_id if model is User else a.workspace_id
                (await session.get(model, row_id)).is_active = False

        asyncio.run(run())

    def watch() -> None:
        with TestClient(app) as client:
            path = f"{API}/monitor/stream?ticket="
            with client.websocket_connect(path + other) as theirs:
                with client.websocket_connect(path + opened) as ws:
                    assert ws.receive_json()["type"] == "bootstrap"
                    assert ws.receive_json()["type"] == "ping"
                    disable()
                    with pytest.raises(WebSocketDisconnect) as closed:
                        for _ in range(100):
                            ws.receive_json()
                    assert closed.value.code == 1008
                with pytest.raises(WebSocketDisconnect), client.websocket_connect(path + unused):
                    pass
                assert {theirs.receive_json()["type"] for _ in range(3)} == {"bootstrap", "ping"}

    await _finishes(watch)
    assert hub._subscribers == {}


async def _finishes(work, within_s: float = 60.0) -> None:
    """Run ``work`` in a thread. A missing message blocks it for good, so do not wait for good."""
    outcome: asyncio.Future = asyncio.get_running_loop().create_future()

    def settle(error: BaseException | None) -> None:
        if not outcome.done():
            outcome.set_exception(error) if error else outcome.set_result(None)

    def run() -> None:
        error = None
        try:
            work()
        except BaseException as exc:  # noqa: BLE001 - raised by the waiting test
            error = exc
        with contextlib.suppress(RuntimeError):  # the test has given up and its loop is closed
            loop.call_soon_threadsafe(settle, error)

    loop = asyncio.get_running_loop()
    # Not asyncio.to_thread: leaving a stuck one behind blocks the loop's own shutdown.
    threading.Thread(target=run, daemon=True).start()
    await asyncio.wait_for(outcome, within_s)


@pytest.mark.parametrize("failures,code", [(1, None), (2, 1011)])
async def test_a_failing_account_check_never_leaves_the_stream_hanging(a, monkeypatch, failures, code):
    """One database hiccup is tolerated. After a second the browser is told, and reconnects."""
    monkeypatch.setattr(monitor, "PING_INTERVAL_S", 0.05)
    real, checks = monitor._may_watch, []

    async def flaky(ticket):
        checks.append(ticket)
        if 1 < len(checks) <= 1 + failures:  # the first one is the handshake's
            raise ConnectionError("database restarting")
        return await real(ticket)

    monkeypatch.setattr(monitor, "_may_watch", flaky)
    ticket = (await a.post(f"{API}/monitor/tickets")).json()["ticket"]

    def watch() -> None:
        with TestClient(app).websocket_connect(f"{API}/monitor/stream?ticket={ticket}") as ws:
            assert ws.receive_json()["type"] == "bootstrap"
            if code is None:
                assert ws.receive_json()["type"] == "ping"
                return
            with pytest.raises(WebSocketDisconnect) as closed:
                ws.receive_json()
            assert closed.value.code == code

    await _finishes(watch)
    assert hub._subscribers == {}
