"""Workspaces, endpoints and loops for tests of events, webhooks and notifications."""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from dataclasses import dataclass, field

import httpx
import pytest
from sqlalchemy import select, update

from control_plane.crypto import encrypt
from control_plane.db.models import Event, Job, User, UserProfile, WebhookDelivery, WebhookSubscription, Workspace
from control_plane.db.session import init_db, session_scope
from control_plane.events.outbox import emit
from control_plane.tenancy import with_scope
from core.utils import outbound
from tests.db import system_session

PUBLIC_IP = "93.184.215.14"
SECRET = "whsec_test"


@dataclass
class Endpoint:
    """The receiving side: keeps what arrives and answers what it is told to."""

    status: int = 200
    body: bytes = b""
    headers: dict[str, str] = field(default_factory=dict)
    error: Exception | None = None
    #: What DNS says; one answer per lookup, the last one stays.
    addresses: list[list[str]] = field(default_factory=lambda: [[PUBLIC_IP]])
    requests: list[httpx.Request] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.error:
            raise self.error

        async def chunks():
            yield self.body

        return httpx.Response(self.status, headers=self.headers, content=chunks())

    async def resolve(self, _host: str, _port: int) -> list[str]:
        return self.addresses.pop(0) if len(self.addresses) > 1 else self.addresses[0]


@pytest.fixture
async def quiet():
    """Nothing left over from other tests is waiting to be dispatched, sent or run."""
    await init_db()
    async with system_session() as session:
        await session.execute(update(Event).values(dispatched_at=Event.occurred_at))
        await session.execute(update(WebhookDelivery).values(status="dead"))
        await session.execute(
            update(Job).where(Job.kind.in_(("notify.send", "brief.on_complete"))).values(status="done")
        )


@pytest.fixture
def endpoint(monkeypatch) -> Endpoint:
    made = Endpoint()
    monkeypatch.setattr(outbound, "_system_resolver", made.resolve)
    monkeypatch.setattr(outbound, "_transport", httpx.MockTransport(made))
    return made


@dataclass
class Tenant:
    workspace_id: str
    user_id: str
    email: str

    def scope(self):
        return with_scope(self.workspace_id, user_id=self.user_id)

    async def emit(self, type, **kwargs) -> Event:
        with self.scope():
            async with session_scope() as session:
                return await emit(session, type, **kwargs)

    async def add(self, row):
        row.workspace_id = self.workspace_id
        async with system_session() as session:
            session.add(row)
        return row

    async def webhook(self, *event_types: str, host: str | None = None, **kwargs) -> WebhookSubscription:
        return await self.add(
            WebhookSubscription(
                url=f"https://{host or uuid.uuid4().hex + '.example.com'}/hook?key=url-key",
                event_types=list(event_types or ["*"]), secret_ciphertext=encrypt(SECRET), **kwargs,
            )
        )

    async def rows(self, model) -> list:
        async with system_session() as session:
            found = await session.execute(
                select(model).where(model.workspace_id == self.workspace_id).order_by(model.id)
            )
            return list(found.scalars())


async def make_tenant(**profile) -> Tenant:
    """A workspace with its owner and profile."""
    sub = uuid.uuid4().hex
    async with system_session() as session:
        user = User(external_id=sub, email=f"{sub}@example.com")
        session.add(user)
        await session.flush()
        workspace = Workspace(name="T", owner_user_id=user.id, timezone="Asia/Kolkata")
        session.add(workspace)
        await session.flush()
        session.add(UserProfile(user_id=user.id, workspace_id=workspace.id, **profile))
    return Tenant(workspace.id, user.id, user.email)


def verify(request: httpx.Request, secret: str = SECRET) -> dict:
    """What a receiver does, written without our own signing code."""
    stamp, body = request.headers["x-voxa-timestamp"], request.content
    expected = hmac.new(secret.encode(), stamp.encode() + b"." + body, hashlib.sha256).hexdigest()
    assert request.headers["x-voxa-signature"] == f"v1={expected}"
    return json.loads(body)
