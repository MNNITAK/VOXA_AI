"""Shared pieces for the connector tests: users, calls, fake providers.

No test contacts a real provider: adapters run against handlers that answer
like the provider's documentation says, at the HTTP layer.
"""

from __future__ import annotations

import os
import sys
import uuid
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import httpx  # noqa: E402
import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

from control_plane.api import deps  # noqa: E402
from control_plane.api.deps import TenantScope  # noqa: E402
from control_plane.connectors import accounts  # noqa: E402
from control_plane.connectors import http as provider_http  # noqa: E402
from control_plane.db.models import (  # noqa: E402
    Call,
    ConnectorAccount,
    RateLimit,
    ToolAudit,
    User,
    UserProfile,
    Workspace,
)
from control_plane.db.session import init_db  # noqa: E402
from control_plane.main import app  # noqa: E402
from control_plane.security.calltoken import mint_call_token  # noqa: E402
from control_plane.tenancy import with_scope  # noqa: E402
from tests.db import system_session  # noqa: E402

API = "/api/v1"
INTERNAL = "/internal/v1"
SERVICE = {"X-Service-Token": os.environ["SERVICE_TOKEN"]}
PHONE = "+919812345678"

_db_ready = False


@dataclass(frozen=True)
class Person:
    user_id: str
    workspace_id: str

    @property
    def scope(self) -> TenantScope:
        return TenantScope(workspace_id=self.workspace_id, source="identity", user_id=self.user_id)


async def ready() -> None:
    global _db_ready
    if not _db_ready:
        await init_db()
        _db_ready = True


@pytest.fixture(autouse=True)
async def no_links_today():
    """Every test sends to the same number, which may have three links a day."""
    await ready()
    async with system_session() as session:
        await session.execute(delete(RateLimit).where(RateLimit.key.startswith("link-to:")))


async def new_person(*, pin_hash: str | None = None, profile: bool = True, **fields) -> Person:
    """A signed-up user with their own workspace."""
    await ready()
    tag = uuid.uuid4().hex
    async with system_session() as session:
        user = User(external_id=f"user_{tag}", email=f"{tag}@example.com")
        workspace = Workspace(name=tag, clerk_org_id=f"user:{tag}")
        session.add_all([user, workspace])
        await session.flush()
        workspace.owner_user_id = user.id
        if profile:
            session.add(
                UserProfile(user_id=user.id, workspace_id=workspace.id, pin_hash=pin_hash, **fields)
            )
        return Person(user.id, workspace.id)


@contextmanager
def signed_in(person: Person):
    """Requests through the app are ``person``'s."""
    app.dependency_overrides[deps.identify] = lambda: person.scope
    try:
        yield
    finally:
        app.dependency_overrides.pop(deps.identify, None)


def http_client(**kwargs) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", **kwargs)


async def new_call(
    person: Person, *, principal: str = "user", direction: str = "web", status: str = "in_progress", **fields
) -> tuple[str, dict[str, str]]:
    """A call in progress, and the headers its worker sends."""
    token, token_hash = mint_call_token()
    fields.setdefault("phone_number", None if direction == "web" else PHONE)
    if principal == "user":
        fields.setdefault("principal_user_id", person.user_id)
    async with system_session() as session:
        call = Call(
            id=str(uuid.uuid4()), workspace_id=person.workspace_id, principal=principal,
            direction=direction, status=status, call_token_hash=token_hash, **fields,
        )
        session.add(call)
    return call.id, {**SERVICE, "X-Call-Token": token}


async def add_account(person: Person, connector_id: str, *, credentials=None, auth_kind="none", **fields) -> str:
    async with system_session() as session:
        account = ConnectorAccount(
            workspace_id=person.workspace_id, user_id=person.user_id, connector_id=connector_id,
            auth_kind=auth_kind, ciphertext=accounts.seal(credentials or {}), **fields,
        )
        session.add(account)
        await session.flush()
        return account.id


async def get_account(account_id: str) -> ConnectorAccount:
    async with system_session() as session:
        return (
            await session.execute(select(ConnectorAccount).where(ConnectorAccount.id == account_id))
        ).scalar_one()


async def audit_of(person: Person) -> list[tuple[str, str, str | None]]:
    """(tool, decision, reason), oldest first."""
    async with system_session() as session:
        rows = await session.execute(
            select(ToolAudit).where(ToolAudit.workspace_id == person.workspace_id).order_by(ToolAudit.id)
        )
        return [(r.tool_name, r.decision, r.reason) for r in rows.scalars()]


async def run(
    client: AsyncClient, call: tuple[str, dict[str, str]], tool: str, arguments=None, token=None, heard=None
) -> dict:
    """One ``/tools/execute`` request that must be accepted. The caller has said the time it names."""
    arguments = arguments or {}
    said = [v for k, v in arguments.items() if k in ("when", "due")] if heard is None else heard
    body = {"call_id": call[0], "tool": tool, "arguments": arguments, "heard": said}
    if token:
        body["confirmation_token"] = token
    response = await client.post(f"{INTERNAL}/tools/execute", json=body, headers=call[1])
    assert response.status_code == 200, response.text
    return response.json()


async def answer(client: AsyncClient, call: tuple[str, dict[str, str]], token: str, reply: str) -> str:
    response = await client.post(
        f"{INTERNAL}/tools/confirm",
        json={"call_id": call[0], "confirmation_token": token, "reply": reply},
        headers=call[1],
    )
    assert response.status_code == 200, response.text
    return response.json()["answer"]


async def run_confirmed(client: AsyncClient, call, tool: str, arguments=None) -> tuple[str, dict]:
    """Ask, say yes, run. Returns the read-back and the final result."""
    asked = await run(client, call, tool, arguments)
    assert asked["status"] == "confirm", asked
    assert await answer(client, call, asked["confirmation_token"], "Yes, go ahead.") == "yes"
    return asked["readback"], await run(client, call, tool, asked["arguments"], asked["confirmation_token"])


class Provider:
    """Records requests and answers them with ``handler``."""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response] | None = None) -> None:
        self.handler = handler or (lambda request: httpx.Response(404))
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)


@pytest.fixture
def provider(monkeypatch) -> Provider:
    fake = Provider()
    monkeypatch.setattr(provider_http, "_transport", httpx.MockTransport(fake))
    return fake


def scoped(person: Person):
    return with_scope(person.workspace_id, user_id=person.user_id)
