"""Two strangers signed in to the same deployment, and a platform admin."""

from __future__ import annotations

import base64
import json
import os
import uuid

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from control_plane.api import deps
from control_plane.auth import StubAuthProvider
from control_plane.db.models import User
from control_plane.db.session import init_db
from control_plane.main import app
from control_plane.services.credentials import upsert
from core.config.settings import Settings, get_settings
from core.utils import outbound
from tests.db import system_session

_ready = False


@pytest.fixture(autouse=True)
async def _database(monkeypatch):
    """The platform's limits are shared, and these tests are not about them."""
    global _ready
    for name in (
        "global_hourly_spike_usd", "lifetime_cap_usd", "max_concurrent_calls", "global_daily_calls",
        "pool_self_usd", "pool_sandbox_usd", "pool_approved_usd", "pool_platform_usd",
    ):
        monkeypatch.setattr(get_settings(), name, 1_000)
    if not _ready:
        await init_db()
        async with system_session() as session:
            for provider in ("sarvam", "groq"):  # placeholders: agents need a "ready" chain
                await upsert(session, provider, "vault-secret")
        _ready = True


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    """Webhook endpoints answer 200 without a lookup or a connection."""

    async def resolve(_host, _port):
        return ["93.184.215.14"]

    async def ok():
        yield b""

    monkeypatch.setattr(outbound, "_system_resolver", resolve)
    monkeypatch.setattr(
        outbound, "_transport", httpx.MockTransport(lambda _: httpx.Response(200, content=ok()))
    )


def token(sub: str) -> str:
    return base64.urlsafe_b64encode(json.dumps({"sub": sub}).encode()).decode()


@pytest.fixture
async def sign_in(monkeypatch):
    """``await sign_in()`` is a client for a brand-new user with their own workspace.

    Its ``workspace_id`` and ``user_id`` say whose it is.
    """
    provider = StubAuthProvider()
    settings = Settings(auth_provider="stub", auto_provision_workspace=True)
    monkeypatch.setattr(deps, "get_auth_provider", lambda: provider)
    monkeypatch.setattr(deps, "get_settings", lambda: settings)
    clients: list[AsyncClient] = []

    async def make(sub: str | None = None, *, admin: bool = False) -> AsyncClient:
        sub = sub or f"user_{uuid.uuid4().hex}"
        client = AsyncClient(
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://test",
            headers={"Authorization": f"Bearer {token(sub)}"},
        )
        clients.append(client)
        me = (await client.get("/api/v1/me")).json()
        client.workspace_id, client.user_id = me["workspace"]["id"], me["user"]["id"]
        client.external_id = sub
        if admin:
            async with system_session() as session:
                (await session.get(User, client.user_id)).is_platform_admin = True
        return client

    yield make
    for client in clients:
        await client.aclose()


@pytest.fixture
async def a(sign_in):
    return await sign_in()


@pytest.fixture
async def b(sign_in):
    return await sign_in()


@pytest.fixture
async def admin(sign_in):
    return await sign_in(admin=True)
