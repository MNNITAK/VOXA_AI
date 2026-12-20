"""Who can reach what (ARCHITECTURE §2.1 S1-S5, §9.2).

Drives the real app with Clerk-style tokens signed by a key generated here, so
the whole path from header to handler is exercised without a Clerk account.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import jwt  # noqa: E402
import pytest  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402
from starlette.websockets import WebSocketDisconnect  # noqa: E402

from control_plane.api import deps  # noqa: E402
from control_plane.auth.clerk import ClerkAuthProvider  # noqa: E402
from control_plane.db.models import DEFAULT_WORKSPACE_ID, Call, User, Workspace  # noqa: E402
from control_plane.db.session import init_db  # noqa: E402
from control_plane.main import app  # noqa: E402
from control_plane.security.calltoken import hash_call_token, mint_call_token  # noqa: E402
from control_plane.security.client_ip import resolve_client_ip  # noqa: E402
from control_plane.security.tickets import MAX_PER_WORKSPACE, TICKET_TTL_S, TicketStore  # noqa: E402
from core.config.schemas import AgentConfig  # noqa: E402
from core.config.settings import Settings  # noqa: E402
from core.utils.clock import FakeClock  # noqa: E402
from tests.calls import run_dials  # noqa: E402
from tests.db import system_session  # noqa: E402
from worker.bridge import ControlPlaneClient, ControlPlaneError  # noqa: E402

API = "/api/v1"
INTERNAL = "/internal/v1"
ISSUER = "https://test.clerk.example"
ORIGIN = "https://app.example.com"
SERVICE = {"X-Service-Token": os.environ["SERVICE_TOKEN"]}

#: Everything that answers without a credential. Adding a line here puts a route
#: on the open internet: §9.2 has to list it too.
PUBLIC_ROUTES = {
    ("GET", "/health"),
    ("GET", f"{API}/public/meta/languages"),
}
#: Signed hooks: the handler checks the sender's signature.
HOOK_PREFIX = f"{API}/hooks"

_db_ready = False


@pytest.fixture(autouse=True)
async def _database():
    global _db_ready
    if not _db_ready:
        await init_db()
        _db_ready = True
    ControlPlaneClient._credentials = None
    yield


@pytest.fixture
async def client():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


@pytest.fixture(scope="module")
def key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture
def clerk(monkeypatch, key):
    """Configure the app as production does. Returns a token factory."""
    provider = ClerkAuthProvider(
        jwks_url="https://unused.example/jwks.json", issuer=ISSUER, authorized_parties=[ORIGIN]
    )
    provider._keys = {"k1": key.public_key()}
    provider._fetched_at = time.monotonic()
    settings = Settings(
        environment="production",
        auth_provider="clerk",
        auth_issuer=ISSUER,
        auth_authorized_parties=ORIGIN,
        auto_provision_workspace=True,
        signup_open=True,
        admin_api_key="admin-" + "k" * 32,
    )
    monkeypatch.setattr(deps, "get_auth_provider", lambda: provider)
    monkeypatch.setattr(deps, "get_settings", lambda: settings)

    def token(sub: str = "user_a", **claims) -> dict[str, str]:
        body = {"iss": ISSUER, "azp": ORIGIN, "sub": sub, "exp": int(time.time()) + 60, **claims}
        signed = jwt.encode(body, key, algorithm="RS256", headers={"kid": "k1"})
        return {"Authorization": f"Bearer {signed}"}

    return token


async def test_the_stt_backup_warning_is_for_admins(client, clerk):
    """It says which provider keys the platform holds."""
    health = await client.get(f"{API}/meta/health", headers=clerk())
    assert health.status_code == 200 and health.json()["warnings"] == []


async def test_a_stranger_is_told_why_sign_up_failed(client, clerk, monkeypatch):
    settings = deps.get_settings().model_copy(update={"signup_open": None})
    monkeypatch.setattr(deps, "get_settings", lambda: settings)
    refused = await client.get(f"{API}/me", headers=clerk(f"user_{uuid.uuid4().hex}"))
    assert (refused.status_code, refused.json()["code"]) == (403, "signup_closed")
    assert isinstance(refused.json()["detail"], str)

    settings = settings.model_copy(update={"signup_open": True, "max_new_workspaces_per_day": 0})
    refused = await client.get(f"{API}/me", headers=clerk(f"user_{uuid.uuid4().hex}"))
    assert (refused.status_code, refused.json()["code"]) == (429, "signup_limit")
    assert refused.headers["Retry-After"]


# --------------------------------------------------------------------------- #
#  Anonymous requests
# --------------------------------------------------------------------------- #


def _routes() -> list[tuple[str, str]]:
    """Every route of the app, from the app itself rather than a list."""
    found: set[tuple[str, str]] = set()

    def walk(routes, prefix=""):
        for route in routes:
            # FastAPI keeps included routers nested; older versions flatten them.
            if nested := getattr(route, "original_router", None):
                walk(nested.routes, prefix + route.include_context.prefix)
            elif methods := getattr(route, "methods", None):
                found.update((m, prefix + route.path) for m in methods - {"HEAD", "OPTIONS"})
            else:
                found.add(("WS", prefix + route.path))

    walk(app.routes)
    return sorted(found)


async def test_every_route_refuses_anonymous_requests(client, clerk):
    routes = _routes()
    assert len(routes) > 70, "route enumeration is broken"
    assert PUBLIC_ROUTES <= set(routes)

    # Each checks its own credential; see the WebSocket tests below.
    sockets = {path for method, path in routes if method == "WS"}
    assert sockets == {f"{API}/monitor/stream", f"{INTERNAL}/monitor/ingest"}

    answered = {}
    for method, path in routes:
        if method == "WS":
            continue
        # Off in production, see test_schema_is_hidden_outside_development.
        if path in {"/docs", "/docs/oauth2-redirect", "/openapi.json"}:
            continue
        url = path.replace("{rest:path}", "x")
        while "{" in url:
            url = url[: url.index("{")] + "x" + url[url.index("}") + 1 :]
        response = await client.request(method, url)
        if response.status_code != 401 and not path.startswith(HOOK_PREFIX):
            answered[(method, path)] = response.status_code

    assert set(answered) == PUBLIC_ROUTES, answered


async def test_a_signed_in_user_gets_in(client, clerk):
    assert (await client.get(f"{API}/agents", headers=clerk())).status_code == 200
    assert (await client.get(f"{API}/monitor/active", headers=clerk())).status_code == 200


@pytest.mark.parametrize(
    "claims",
    [
        {"azp": "https://evil.example.com"},
        {"azp": None},
        {"iss": "https://other.example"},
        {"exp": 1},
    ],
)
async def test_a_token_that_is_not_ours_is_401(client, clerk, claims):
    assert (await client.get(f"{API}/agents", headers=clerk(**claims))).status_code == 401


@pytest.mark.parametrize("alg", ["ES256", "ES384", ["RS256"], {}, None, 5])
async def test_a_token_whose_algorithm_does_not_fit_is_401(client, clerk, alg):
    """The header is attacker-controlled: a bad one is a refusal, not a crash."""
    _, claims, signature = clerk()["Authorization"].removeprefix("Bearer ").split(".")
    kid = jwt.get_unverified_header(clerk()["Authorization"].removeprefix("Bearer "))["kid"]
    header = base64.urlsafe_b64encode(json.dumps({"alg": alg, "kid": kid}).encode()).decode().rstrip("=")
    response = await client.get(
        f"{API}/agents", headers={"Authorization": f"Bearer {header}.{claims}.{signature}"}
    )
    assert response.status_code == 401


async def test_users_cannot_reach_admin_or_internal_routes(client, clerk):
    assert (await client.get(f"{API}/admin/users", headers=clerk())).status_code == 403
    assert (await client.get(f"{INTERNAL}/credentials", headers=clerk())).status_code == 401


async def test_admin_key_opens_admin_routes_only(client, clerk):
    admin = {"X-API-Key": "admin-" + "k" * 32}
    assert (await client.get(f"{API}/admin/credentials", headers=admin)).status_code == 200
    assert (await client.get(f"{API}/agents", headers=admin)).status_code == 403
    assert (await client.get(f"{INTERNAL}/credentials", headers=admin)).status_code == 401


async def test_service_token_does_not_open_the_dashboard_api(client, clerk):
    assert (await client.get(f"{API}/agents", headers=SERVICE)).status_code == 401


async def test_parallel_first_requests_create_one_user_and_workspace(client, clerk):
    """The dashboard's first page load fires several requests at once."""
    from sqlalchemy import func, select

    sub = f"user_{uuid.uuid4().hex}"
    responses = await asyncio.gather(
        *(client.get(f"{API}/agents", headers=clerk(sub)) for _ in range(6))
    )
    assert [r.status_code for r in responses] == [200] * 6

    async with system_session() as session:
        users = select(func.count()).select_from(User).where(User.external_id == sub)
        workspaces = (
            select(func.count()).select_from(Workspace).where(Workspace.clerk_org_id == f"user:{sub}")
        )
        assert (await session.execute(users)).scalar_one() == 1
        assert (await session.execute(workspaces)).scalar_one() == 1


# --------------------------------------------------------------------------- #
#  Refusing to start
# --------------------------------------------------------------------------- #

DEPLOYED = {
    "environment": "production",
    "auth_provider": "clerk",
    "auth_issuer": ISSUER,
    "auth_authorized_parties": ORIGIN,
    "service_token": "s" * 32,
    "proxy_secret": "p" * 32,
}


def test_a_complete_deployment_has_no_access_problems():
    assert Settings(**DEPLOYED).access_problems() == []
    assert Settings(environment="development", service_token=None).access_problems() == []


@pytest.mark.parametrize(
    "change,names",
    [
        ({"auth_provider": "none"}, "AUTH_PROVIDER"),
        ({"auth_provider": "stub"}, "AUTH_PROVIDER"),
        ({"auth_issuer": ""}, "AUTH_ISSUER"),
        ({"auth_authorized_parties": ""}, "AUTH_AUTHORIZED_PARTIES"),
        ({"service_token": ""}, "SERVICE_TOKEN"),
        ({"proxy_secret": ""}, "PROXY_SECRET"),
        ({"admin_api_key": "short"}, "ADMIN_API_KEY"),
        ({"service_token": "p" * 32}, "different"),
        ({"api_key": "s" * 32}, "different"),
        ({"environment": "prodution", "auth_provider": "none"}, "AUTH_PROVIDER"),
    ],
)
async def test_an_incomplete_deployment_refuses_to_start(monkeypatch, change, names):
    from control_plane import main

    settings = Settings(**{**DEPLOYED, **change})
    monkeypatch.setattr(main, "get_settings", lambda: settings)

    with pytest.raises(main.InsecureConfiguration, match=names):
        async with main.lifespan(app):
            pytest.fail("the API started")


@pytest.mark.parametrize("environment", [{}, {"environment": "development"}])
async def test_an_install_that_relied_on_api_key_does_not_become_open(monkeypatch, environment):
    """API_KEY used to close the API. Ignoring it must not open one on upgrade."""
    from control_plane import main

    settings = Settings(api_key="k" * 40, **environment)
    assert not settings.open_access
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    with pytest.raises(main.InsecureConfiguration, match="ENVIRONMENT=production.*ADMIN_API_KEY"):
        async with main.lifespan(app):
            pytest.fail("the API started")

    assert Settings(api_key=" ", **environment).open_access  # blank, as in an old .env
    # Closed by Clerk, so the leftover key is harmless.
    assert Settings(api_key="k" * 40, auth_provider="clerk", **environment).access_problems() == []


@pytest.mark.parametrize(
    "environment,local",
    [
        ("development", True), (" Dev ", True), ("local", True), ("test", True),
        ("production", False), ("production ", False), ("staging", False), ("", False),
    ],
)
def test_anything_not_explicitly_local_is_production(environment, local):
    settings = Settings(environment=environment)
    assert (settings.is_local, settings.is_production) == (local, not local)


def test_containers_are_closed_by_default():
    root = Path(__file__).resolve().parents[1]
    assert "ENVIRONMENT=production" in (root / "Dockerfile").read_text()
    compose = (root / "docker-compose.yml").read_text()
    assert '"127.0.0.1:8000:8000"' in compose
    assert '- "8000:8000"' not in compose


def test_schema_is_hidden_outside_development():
    import subprocess

    code = "from control_plane.main import app; print(app.openapi_url, app.docs_url, app.redoc_url)"
    env = {**os.environ, "ENVIRONMENT": "production"}
    out = subprocess.run(
        [sys.executable, "-c", code],
        env=env, capture_output=True, text=True, check=True,
        cwd=Path(__file__).resolve().parents[1],
    )
    assert out.stdout.strip().splitlines()[-1] == "None None None"


# --------------------------------------------------------------------------- #
#  Internal API and call tokens
# --------------------------------------------------------------------------- #


async def _call(**fields) -> tuple[str, str]:
    token, token_hash = mint_call_token()
    fields.setdefault("id", str(uuid.uuid4()))
    async with system_session() as session:
        call = Call(
            workspace_id=DEFAULT_WORKSPACE_ID, status="in_progress",
            direction="web", call_token_hash=token_hash, **fields,
        )
        session.add(call)
    return call.id, token


async def test_a_call_token_opens_only_its_own_call(client):
    call_a, token_a = await _call()
    call_b, token_b = await _call()

    for path in (f"/calls/{call_a}/ended", f"/calls/{call_a}/vad/chunks"):
        for headers in (
            {},
            SERVICE,
            {"X-Call-Token": token_a},
            {**SERVICE, "X-Call-Token": token_b},
            {**SERVICE, "X-Call-Token": hash_call_token(token_a)},
        ):
            response = await client.post(INTERNAL + path, json={}, headers=headers)
            assert response.status_code == 401, (path, headers)

    ended = await client.post(
        f"{INTERNAL}/calls/{call_a}/ended",
        json={"status": "completed", "summary": "done"},
        headers={**SERVICE, "X-Call-Token": token_a},
    )
    assert (ended.status_code, ended.json()) == (200, {"status": "recorded"})
    async with system_session() as session:
        assert (await session.get(Call, call_a)).summary == "done"
        assert (await session.get(Call, call_b)).status == "in_progress"


async def test_a_call_never_dispatched_has_no_valid_token(client):
    async with system_session() as session:
        call = Call(id=str(uuid.uuid4()), workspace_id=DEFAULT_WORKSPACE_ID, direction="web")
        session.add(call)
    for token in ("", "None", "x"):
        response = await client.get(
            f"{INTERNAL}/calls/{call.id}/plan", headers={**SERVICE, "X-Call-Token": token}
        )
        assert response.status_code == 401


# --------------------------------------------------------------------------- #
#  What LiveKit sees
# --------------------------------------------------------------------------- #


class FakeLiveKit:
    """Records what would have been sent to LiveKit."""

    def __init__(self) -> None:
        self.dispatches, self.rooms, self.dials = [], [], []
        self.agent_dispatch = SimpleNamespace(create_dispatch=self._record(self.dispatches))
        self.room = SimpleNamespace(create_room=self._record(self.rooms))
        self.sip = SimpleNamespace(create_sip_participant=self._record(self.dials))

    async def aclose(self) -> None: ...

    @staticmethod
    def _record(into):
        async def call(request, **_options):
            into.append(request)
            return SimpleNamespace(id="AD_1", sip_call_id="SC_1")
        return call


@pytest.fixture
def livekit(monkeypatch):
    from control_plane.services import telephony as module
    from control_plane.services.telephony import telephony

    fake = FakeLiveKit()
    monkeypatch.setitem(module._backends, "fake", module.LiveKitDialBackend())
    monkeypatch.setattr(telephony, "_client", lambda: fake)
    monkeypatch.setattr(telephony, "dial_client", lambda: fake)
    monkeypatch.setattr(
        telephony,
        "settings",
        SimpleNamespace(
            fake_telephony=False, sip_trunk_id="ST_1", livekit_configured=True,
            livekit_api_key="lk", livekit_api_secret="s" * 32,
        ),
    )
    return fake


async def _agent(client, headers=None) -> str:
    config = AgentConfig(name="Access", goal="Confirm.").model_dump(mode="json")
    for provider in ("sarvam", "groq"):  # placeholders in the throwaway database
        await client.put(
            f"{API}/admin/credentials", json={"provider": provider, "secret": "vault-secret"}
        )
    created = await client.post(f"{API}/agents", json={"name": "Access", "config": config})
    assert created.status_code == 201, created.text
    return created.json()["id"]


def _assert_clean(fake: FakeLiveKit, call_id: str) -> str:
    """Only ids reach LiveKit. Returns the call token."""
    (dispatch,) = fake.dispatches
    metadata = json.loads(dispatch.metadata)
    assert set(metadata) == {"call_id", "call_token"}
    assert metadata["call_id"] == call_id
    assert dispatch.room == f"call-{call_id[:12]}"
    return metadata["call_token"]


@pytest.mark.usefixtures("gate_open")
async def test_dials_left_by_other_tests_stay_out_of_the_way(client, livekit):
    agent_id = await _agent(client)
    left, mine = [
        (
            await client.post(f"{API}/calls", json={"agent_id": agent_id, "phone_number": phone})
        ).json()["id"]
        for phone in ("+919800000004", "+919800000005")
    ]
    await run_dials(mine)
    assert [json.loads(d.metadata)["call_id"] for d in livekit.dispatches] == [mine] != [left]


@pytest.mark.usefixtures("gate_open")
async def test_phone_call_metadata_is_call_id_and_token_only(client, livekit):
    agent_id = await _agent(client)
    created = await client.post(
        f"{API}/calls",
        json={"agent_id": agent_id, "phone_number": "+919800000001", "variables": {"visits": 3}},
    )
    body = created.json()
    assert (created.status_code, body["status"]) == (201, "queued"), body
    await run_dials(body["id"])
    body = (await client.get(f"{API}/calls/{body['id']}")).json()
    assert body["status"] == "in_progress", body  # the fake answers at once

    token = _assert_clean(livekit, body["id"])
    (dial,) = livekit.dials
    assert dial.room_name == body["room_name"]
    assert "9800000001" not in livekit.dispatches[0].SerializeToString().decode("latin-1")
    assert "9800000001" not in dial.room_name + dial.participant_identity

    async with system_session() as session:
        call = await session.get(Call, body["id"])
        assert call.call_token_hash == hash_call_token(token)
        assert token not in json.dumps(call.call_metadata)

    # The worker's real client against the real API.
    worker = ControlPlaneClient(
        "http://test", os.environ["SERVICE_TOKEN"], transport=ASGITransport(app=app)
    )
    plan = await worker.fetch_plan(body["id"], token)
    assert plan.phone == "+919800000001"
    assert plan.direction == "outbound"
    assert plan.variables == {"visits": "3"}
    assert AgentConfig.model_validate(plan.agent_config).name == "Access"
    assert (await worker.fetch_credentials())["sarvam"] == "vault-secret"


@pytest.mark.usefixtures("gate_open")
async def test_the_plan_is_readable_before_the_phone_rings(client, livekit):
    """The worker asks from another connection while the dial is in progress."""
    agent_id = await _agent(client)
    seen = []

    async def dispatch(request):
        job = json.loads(request.metadata)
        response = await client.get(
            f"{INTERNAL}/calls/{job['call_id']}/plan",
            headers={**SERVICE, "X-Call-Token": job["call_token"]},
        )
        seen.append(response.status_code)
        return SimpleNamespace(id="AD_1")

    livekit.agent_dispatch.create_dispatch = dispatch
    created = await client.post(
        f"{API}/calls", json={"agent_id": agent_id, "phone_number": "+919800000002"}
    )
    await run_dials(created.json()["id"])
    assert seen == [200]


@pytest.mark.usefixtures("gate_open")
async def test_web_call_metadata_is_call_id_and_token_only(client, livekit):
    agent_id = await _agent(client)
    started = (await client.post(f"{API}/calls/web", json={"agent_id": agent_id})).json()
    call_id = started["call_id"]
    assert livekit.dispatches == []

    connected = await client.post(f"{API}/calls/web/{call_id}/connect")
    assert connected.json()["status"] == "in_progress", connected.text
    token = _assert_clean(livekit, call_id)
    assert livekit.rooms[0].name == livekit.dispatches[0].room == started["room_name"]

    plan = (
        await client.get(
            f"{INTERNAL}/calls/{call_id}/plan", headers={**SERVICE, "X-Call-Token": token}
        )
    ).json()
    assert (plan["direction"], plan["phone"]) == ("web", "")
    assert plan["metadata"] == {"channel": "web", "timezone": plan["timezone"]}

    again = await client.post(f"{API}/calls/web/{call_id}/connect")
    assert again.status_code == 400
    assert len(livekit.dispatches) == 1


@pytest.mark.usefixtures("gate_open")
async def test_a_retry_gets_its_own_plan_and_token(client, livekit):
    agent_id = await _agent(client)
    first = (
        await client.post(
            f"{API}/calls",
            json={
                "agent_id": agent_id, "phone_number": "+919800000003", "metadata": {"ref": "x1"},
            },
        )
    ).json()
    assert (await client.post(f"{API}/calls/{first['id']}/retry")).status_code == 400  # not over
    await run_dials(first["id"])
    token = json.loads(livekit.dispatches[0].metadata)["call_token"]
    ended = {"status": "failed"}
    headers = {**SERVICE, "X-Call-Token": token}
    await client.post(f"{INTERNAL}/calls/{first['id']}/ended", json=ended, headers=headers)
    second = (await client.post(f"{API}/calls/{first['id']}/retry")).json()
    again = (await client.post(f"{API}/calls/{first['id']}/retry")).json()
    assert again["id"] == second["id"]  # a second click does not ring twice
    await run_dials(second["id"])

    jobs = [json.loads(d.metadata) for d in livekit.dispatches]
    assert [j["call_id"] for j in jobs] == [first["id"], second["id"]]
    assert jobs[0]["call_token"] != jobs[1]["call_token"]
    async with system_session() as session:
        metadata = (await session.get(Call, second["id"])).call_metadata
    assert metadata["plan"]["call_id"] == second["id"]
    assert metadata["plan"]["metadata"]["ref"] == "x1"
    assert "plan" not in metadata["plan"]["metadata"]


async def test_the_plan_is_gone_once_the_call_has_ended(client):
    call_id, token = await _call(call_metadata={"plan": {"call_id": "x"}})
    headers = {**SERVICE, "X-Call-Token": token}
    await client.post(f"{INTERNAL}/calls/{call_id}/ended", json={}, headers=headers)
    plan = await client.get(f"{INTERNAL}/calls/{call_id}/plan", headers=headers)
    assert plan.status_code == 409


async def test_a_call_without_a_plan_is_not_mistaken_for_one_that_ended(client):
    call_id, token = await _call()
    headers = {**SERVICE, "X-Call-Token": token}
    plan = await client.get(f"{INTERNAL}/calls/{call_id}/plan", headers=headers)
    assert (plan.status_code, plan.json()["detail"]) == (404, "this call has no plan")


# --------------------------------------------------------------------------- #
#  Monitor WebSockets
# --------------------------------------------------------------------------- #


def _refused(client: TestClient, url: str, **kwargs) -> bool:
    try:
        with client.websocket_connect(url, **kwargs) as ws:
            ws.receive_json()
    except WebSocketDisconnect:
        return True
    return False


def test_monitor_stream_takes_a_ticket_once(clerk):
    client = TestClient(app)
    stream = f"{API}/monitor/stream"

    assert client.post(f"{API}/monitor/tickets").status_code == 401
    issued = client.post(f"{API}/monitor/tickets", headers=clerk())
    assert issued.status_code == 201
    ticket = issued.json()["ticket"]

    assert _refused(client, stream)
    assert _refused(client, f"{stream}?ticket=wrong")
    assert _refused(client, f"{stream}?api_key={'admin-' + 'k' * 32}")
    with client.websocket_connect(f"{stream}?ticket={ticket}") as ws:
        assert ws.receive_json()["type"] == "bootstrap"
    assert _refused(client, f"{stream}?ticket={ticket}")


def test_tickets_expire_and_stay_bounded():
    clock = FakeClock()
    store = TicketStore(clock)

    expired = store.issue("ws_a")
    clock.advance(TICKET_TTL_S)
    assert store.consume(expired) is None

    ticket = store.consume(store.issue("ws_a", user_id="u1"))
    assert (ticket.workspace_id, ticket.user_id, ticket.is_platform_admin) == ("ws_a", "u1", False)

    other = store.issue("ws_b")
    mine = [store.issue("ws_a") for _ in range(MAX_PER_WORKSPACE + 5)]
    assert store.consume(mine[0]) is None
    assert store.consume(mine[-1]) is not None
    assert store.consume(other).workspace_id == "ws_b"


async def test_monitor_ingest_needs_the_service_token_and_the_call_token():
    call_id, token = await _call()

    def drive() -> None:
        client = TestClient(app)
        ingest = f"{INTERNAL}/monitor/ingest"
        assert _refused(client, ingest)
        assert _refused(client, f"{ingest}?api_key=x", headers={"X-Service-Token": "wrong"})

        with client.websocket_connect(ingest, headers=SERVICE) as ws:
            for guess, summary in (("wrong", "forged"), (token, "real")):
                ws.send_json(
                    {
                        "type": "call_ended", "call_id": call_id, "call_token": guess,
                        "result": {"status": "completed", "summary": summary},
                    }
                )
            # Closing the test client cancels a handler that is still writing.
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                if client.get(f"{API}/calls/{call_id}").json()["summary"]:
                    break
                time.sleep(0.05)

    await asyncio.to_thread(drive)
    async with system_session() as session:
        call = await session.get(Call, call_id)
        assert (call.status, call.summary) == ("completed", "real")


async def test_forged_call_end_changes_nothing():
    from control_plane.api.internal import _handle_ingest

    call_id, _ = await _call()
    for message in ({}, {"call_token": None}, {"call_token": "wrong"}):
        await _handle_ingest({"type": "call_ended", "call_id": call_id, "result": {}, **message})
    async with system_session() as session:
        assert (await session.get(Call, call_id)).status == "in_progress"


# --------------------------------------------------------------------------- #
#  Client address
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "headers,peer,expected",
    [
        # Straight from a stranger: nothing it says is believed.
        ({"x-client-ip": "1.1.1.1", "x-forwarded-for": "2.2.2.2"}, "9.9.9.9", "9.9.9.9"),
        ({"x-client-ip": "1.1.1.1", "x-proxy-auth": "wrong"}, "9.9.9.9", "9.9.9.9"),
        # The dashboard proxy.
        ({"x-client-ip": "1.1.1.1", "x-proxy-auth": "secret"}, "172.20.0.5", "1.1.1.1"),
        ({"x-client-ip": "junk", "x-proxy-auth": "secret"}, "9.9.9.9", "9.9.9.9"),
        # Caddy: the entry it appended, not the ones the client sent.
        ({"x-forwarded-for": "6.6.6.6, 2.2.2.2"}, "172.20.0.2", "2.2.2.2"),
        ({"x-forwarded-for": "2001:db8::1"}, "172.20.0.2", "2001:db8::1"),
        ({}, "172.20.0.2", "172.20.0.2"),
        ({}, None, None),
    ],
)
def test_client_ip_is_believed_only_from_our_proxies(headers, peer, expected):
    assert (
        resolve_client_ip(
            headers, peer, proxy_secret="secret", trusted_proxies=["not-an-ip", "172.20.0.0/29"]
        )
        == expected
    )


def test_unset_proxy_secret_trusts_nobody():
    headers = {"x-client-ip": "1.1.1.1", "x-proxy-auth": ""}
    assert resolve_client_ip(headers, "9.9.9.9", proxy_secret=None, trusted_proxies=[]) == "9.9.9.9"


# --------------------------------------------------------------------------- #
#  Worker
# --------------------------------------------------------------------------- #


def test_worker_accepts_only_the_new_metadata():
    from worker.agent import CannotRun, _parse_job

    assert _parse_job('{"call_id": "c", "call_token": "t"}') == ("c", "t")
    # Inbound jobs come from a dispatch rule and carry nothing.
    assert _parse_job("") is None
    for old in ('{"call_id": "c", "agent_config": {}, "credentials": {}}', "junk", "[]", "null"):
        with pytest.raises(CannotRun):
            _parse_job(old)


def test_worker_refuses_a_plan_it_cannot_honour():
    from core.briefs.plan import CallGuards, CallPlan
    from worker.agent import CannotRun, _check_supported

    base = dict(call_id="c", workspace_id="w", purpose="service", timezone="UTC", phone="")
    _check_supported(CallPlan(**base))
    _check_supported(CallPlan(**base, first_message="Hello.", extra_context="# This call"))
    for extra in (
        {"mode": "scripted_tts"},
        {"guards": CallGuards(confirm_actions=False)},
        {"guards": CallGuards(price={"side": "buyer"})},
        {"tools": [{"name": "x"}]},
        {"transfer_targets": [{"label": "Asha", "kind": "other"}]},
    ):
        with pytest.raises(CannotRun):
            _check_supported(CallPlan(**base, **extra))


async def _run_worker(monkeypatch, call_id: str, token: str, *, transport=None) -> None:
    """Run the worker's entrypoint for one dispatched call it cannot start.

    Asserts that it hung up: a call it gives up on must not leave the callee
    listening to silence.
    """
    from worker import agent as worker
    from worker import bridge

    deleted, shutdown = [], []

    async def delete_room(request):
        deleted.append(request.room)

    async def nothing(*args, **kwargs):
        return None

    monkeypatch.setattr(bridge, "RETRY_DELAYS_S", (0, 0))
    monkeypatch.setattr(
        worker.api,
        "LiveKitAPI",
        lambda **_: SimpleNamespace(room=SimpleNamespace(delete_room=delete_room), aclose=nothing),
    )
    monkeypatch.setattr(
        worker,
        "ControlPlaneClient",
        lambda url, service_token: ControlPlaneClient(
            url, service_token, transport=transport or ASGITransport(app=app)
        ),
    )
    await worker.entrypoint(
        SimpleNamespace(
            connect=nothing,
            job=SimpleNamespace(metadata=json.dumps({"call_id": call_id, "call_token": token})),
            room=SimpleNamespace(name="call-x"),
            shutdown=lambda reason: shutdown.append(reason),
        )
    )
    assert deleted == ["call-x"]
    assert len(shutdown) == 1


async def test_worker_reports_a_plan_it_cannot_honour(client, monkeypatch):
    call_id = str(uuid.uuid4())
    plan = {
        "call_id": call_id, "workspace_id": "w", "purpose": "service", "timezone": "UTC",
        "phone": "", "mode": "scripted_tts",
    }
    _, token = await _call(id=call_id, call_metadata={"plan": plan})
    await _run_worker(monkeypatch, call_id, token)

    async with system_session() as session:
        call = await session.get(Call, call_id)
        assert call.status == "failed"
        assert "mode" in call.error


async def test_worker_reports_a_plan_it_cannot_fetch(client, monkeypatch):
    import httpx

    class PlanIsBroken(ASGITransport):
        async def handle_async_request(self, request):
            if request.url.path.endswith("/plan"):
                return httpx.Response(500, request=request)
            return await super().handle_async_request(request)

    call_id, token = await _call()
    await _run_worker(monkeypatch, call_id, token, transport=PlanIsBroken(app=app))

    async with system_session() as session:
        call = await session.get(Call, call_id)
        assert call.status == "failed"
        assert "/plan: HTTP 500" in call.error


async def test_worker_leaves_a_finished_call_alone(client, monkeypatch):
    """A job that starts late must not turn a finished call into a failed one."""
    call_id, token = await _call()
    result = {"status": "completed", "summary": "done"}
    headers = {**SERVICE, "X-Call-Token": token}
    await client.post(f"{INTERNAL}/calls/{call_id}/ended", json=result, headers=headers)
    await _run_worker(monkeypatch, call_id, token)

    async with system_session() as session:
        assert (await session.get(Call, call_id)).status == "completed"


async def test_worker_client_retries_outages_but_not_refusals(monkeypatch):
    import httpx

    from worker import bridge

    monkeypatch.setattr(bridge, "RETRY_DELAYS_S", (0, 0))
    answers = [httpx.ConnectError("down"), httpx.Response(503), httpx.Response(200, json={"credentials": {"a": "b"}})]
    requests = []

    def handle(request):
        requests.append(request)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    worker = ControlPlaneClient("http://cp", "svc", transport=httpx.MockTransport(handle))
    assert await worker.fetch_credentials() == {"a": "b"}
    assert await worker.fetch_credentials() == {"a": "b"}  # cached
    assert len(requests) == 3
    assert requests[0].headers["x-service-token"] == "svc"

    answers[:] = [httpx.Response(401)]
    with pytest.raises(ControlPlaneError, match="401"):
        await worker.fetch_plan("c", "t")
    assert len(requests) == 4


async def test_reporter_sends_its_tokens_as_headers():
    """Never in the URL, where access logs would keep them."""
    from worker.reporter import MonitorReporter

    reporter = MonitorReporter("http://cp:8000", service_token="svc", call_token="tok")
    assert reporter._ws_url == "ws://cp:8000/internal/v1/monitor/ingest"
    assert reporter._headers == {"X-Service-Token": "svc", "X-Call-Token": "tok"}
