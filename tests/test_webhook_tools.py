"""Webhook tools: who may have them, and what they may reach (ARCHITECTURE §8)."""

from __future__ import annotations

import os

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import httpx
import pytest
from aiohttp import web

from control_plane.db.models import Agent, Call, User
from core.config.schemas import AgentConfig, ToolConfig
from core.engine.tools.context import ToolExecutionContext
from core.engine.tools.registry import ToolRegistry
from core.providers.base import ToolCall
from core.utils import outbound
from tests.db import system_session
from tests.isolation.conftest import _database, admin, sign_in  # noqa: F401

API = "/api/v1"
PUBLIC = "93.184.215.14"


# --------------------------------------------------------------------------- #
#  What a webhook may reach
# --------------------------------------------------------------------------- #


def _tool(url: str, **fields) -> ToolConfig:
    return ToolConfig(name="lookup", description="d", kind="webhook", url=url, **fields)


async def _run(tool: ToolConfig):
    registry = ToolRegistry([tool], ToolExecutionContext(call_id="c1"))
    try:
        return await registry.execute(ToolCall(id="t", name="lookup", arguments={"q": 1}))
    finally:
        await registry.aclose()


async def test_a_webhook_cannot_reach_this_machine_or_the_metadata_server():
    """A fake metadata server that answers like Google's, as the reviewer did."""
    hits = []

    async def metadata(request):
        hits.append(request.path)
        return web.Response(text="ya29.secret-token")

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", metadata)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        for host in ("127.0.0.1", "localhost"):
            for scheme in ("http", "https"):
                url = f"{scheme}://{host}:{port}/computeMetadata/v1/token"
                result = await _run(_tool(url, headers={"Metadata-Flavor": "Google"}))
                assert not result.ok and "ya29" not in result.content, url
        assert not (await _run(_tool("http://169.254.169.254/", timeout_ms=300))).ok
    finally:
        await runner.cleanup()
    assert hits == []


@pytest.fixture
def network(monkeypatch):
    """Public DNS for every name, and a transport the test scripts."""
    seen: list[httpx.Request] = []
    replies: list[httpx.Response] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return replies.pop(0)

    async def resolve(host: str, port: int) -> list[str]:
        return [PUBLIC]

    monkeypatch.setattr(outbound, "_system_resolver", resolve)
    monkeypatch.setattr(outbound, "_transport", httpx.MockTransport(handler), raising=False)

    def script(status: int, body: bytes = b"", **headers) -> None:
        async def chunks():
            yield body

        replies.append(httpx.Response(status, content=chunks(), headers=headers))

    script.seen = seen
    return script


async def test_a_webhook_answers_and_redirects_are_not_followed(network):
    network(200, b'{"result": "Open till nine."}')
    result = await _run(_tool("https://crm.example.com/x", headers={"host": "evil", "X-Key": "k"}))
    assert (result.ok, result.content) == (True, "Open till nine.")
    [request] = network.seen
    assert request.url.host == PUBLIC
    assert request.headers.get_list("host") == ["crm.example.com"]
    assert request.headers["x-key"] == "k"

    network(302, b"", location="https://169.254.169.254/")
    assert not (await _run(_tool("https://crm.example.com/x"))).ok
    assert len(network.seen) == 2


async def test_a_webhook_answer_is_capped(network, monkeypatch):
    monkeypatch.setattr(outbound, "MAX_RESPONSE_BYTES", 10)
    network(200, b"x" * 11)
    assert not (await _run(_tool("https://crm.example.com/x"))).ok


# --------------------------------------------------------------------------- #
#  Who may have one
# --------------------------------------------------------------------------- #


def _config() -> dict:
    config = AgentConfig(name="x", tools=[_tool("https://crm.example.com/x")])
    return config.model_dump(mode="json")


async def _plant(client) -> str:
    """An agent saved with a webhook before this rule existed."""
    async with system_session() as session:
        agent = Agent(workspace_id=client.workspace_id, name="old", config=_config())
        session.add(agent)
        await session.flush()
        return agent.id


async def test_only_admins_can_save_a_webhook(sign_in, admin):  # noqa: F811
    user = await sign_in()
    for client, ok in ((user, False), (admin, True)):
        made = await client.post(f"{API}/agents", json={"name": "x", "config": _config()})
        assert made.status_code == (201 if ok else 403), made.text
        old = await _plant(client)
        for method, path, body in (
            ("PATCH", f"{API}/agents/{old}", {"config": _config()}),
            ("POST", f"{API}/agents/{old}/duplicate", None),
        ):
            answer = await client.request(method, path, json=body)
            assert answer.is_success is ok, (method, path, answer.text)
            assert ok or answer.status_code == 403
    # Nothing else about the old agent is frozen, and it can be cleaned up.
    mine = await _plant(user)
    assert (await user.patch(f"{API}/agents/{mine}", json={"name": "y"})).status_code == 200
    clean = {"config": AgentConfig(name="y").model_dump(mode="json")}
    assert (await user.patch(f"{API}/agents/{mine}", json=clean)).status_code == 200


async def test_a_webhook_already_saved_does_not_reach_the_worker(sign_in, admin):  # noqa: F811
    user = await sign_in()
    for client, kept in ((user, []), (admin, ["lookup"])):
        agent = await _plant(client)
        made = await client.post(
            f"{API}/calls", json={"agent_id": agent, "phone_number": "+919800000001"}
        )
        assert made.status_code == 201, made.text
        async with system_session() as session:
            plan = (await session.get(Call, made.json()["id"])).call_metadata["plan"]
        assert [t["name"] for t in plan["agent_config"]["tools"] if t["kind"] != "connector"] == [*kept, "opt_out"]


async def test_losing_admin_stops_the_webhooks_too(admin):  # noqa: F811
    agent = await _plant(admin)
    async with system_session() as session:
        (await session.get(User, admin.user_id)).is_platform_admin = False
    made = await admin.post(
        f"{API}/calls", json={"agent_id": agent, "phone_number": "+919800000001"}
    )
    async with system_session() as session:
        plan = (await session.get(Call, made.json()["id"])).call_metadata["plan"]
    assert [t["name"] for t in plan["agent_config"]["tools"] if t["kind"] != "connector"] == ["opt_out"]
