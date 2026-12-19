"""The public entry: the real Caddyfile, run by a real Caddy (ARCHITECTURE §9.1, §9.2).

Needs the caddy binary (``CADDY_BIN`` or ``caddy`` on PATH). The dashboard part
also needs ``npm ci`` in dashboard/. CI sets ``REQUIRE_EDGE_TESTS=1``, so there a
missing tool is a failure and not a skip.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import signal
import socket
import subprocess
import threading
import time
from pathlib import Path

import httpx
import pytest
import uvicorn
from fastapi import FastAPI, Request, WebSocket

from control_plane.api.deps import ClientIP
from core.config.settings import get_settings

ROOT = Path(__file__).resolve().parents[1]
CADDYFILE = ROOT / "deploy" / "caddy" / "Caddyfile"
CADDY = os.environ.get("CADDY_BIN") or shutil.which("caddy")
NEXT = ROOT / "dashboard" / "node_modules" / ".bin" / "next"
REQUIRED = bool(os.environ.get("REQUIRE_EDGE_TESTS"))
SECRET = "edge-test-proxy-secret-not-a-real-one"
FORGED = {
    "X-Forwarded-For": "6.6.6.6",
    "X-Real-IP": "6.6.6.6",
    "X-Client-IP": "6.6.6.6",
    "Forwarded": "for=6.6.6.6",
}

pytestmark = pytest.mark.skipif(not CADDY and not REQUIRED, reason="caddy is not installed")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_for(url: str, process: subprocess.Popen | None = None, seconds: float = 20) -> None:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if process is not None and process.poll() is not None:
            break
        with contextlib.suppress(httpx.HTTPError):
            httpx.get(url, verify=False, timeout=seconds)
            return
        time.sleep(0.1)
    raise AssertionError(f"{url} did not answer")


@contextlib.contextmanager
def _serve(app: FastAPI):
    """The app on a free port.

    uvicorn itself rewrites the peer from X-Forwarded-For when the peer is
    loopback. In production Caddy never is, so that is off here: these tests
    must exercise TRUSTED_PROXIES.
    """
    config = uvicorn.Config(
        app, host="127.0.0.1", port=_free_port(), log_level="warning", proxy_headers=False
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    try:
        _wait_for(f"http://127.0.0.1:{server.config.port}/")
        yield f"127.0.0.1:{server.config.port}"
    finally:
        server.should_exit = True
        thread.join(10)


def _echo(name: str) -> FastAPI:
    """Says which upstream it is, what it received and whom it takes the caller for."""
    app = FastAPI(docs_url=None, openapi_url=None)

    @app.websocket("/{path:path}")
    async def socket_echo(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.send_json({"upstream": name, "xff": websocket.headers.get("x-forwarded-for")})
        await websocket.close()

    @app.api_route("/{path:path}", methods=["GET", "POST"])
    async def echo(request: Request, ip: ClientIP) -> dict:
        return {
            "upstream": name,
            "path": request.scope["path"],
            "headers": dict(request.headers),
            "client_ip": ip,
        }

    return app


@contextlib.contextmanager
def _caddy(tmp_path: Path, control_plane: str, dashboard: str):
    http_port, https_port = _free_port(), _free_port()
    log = (tmp_path / "caddy.log").open("wb")
    process = subprocess.Popen(
        [CADDY or "caddy", "run", "--config", str(CADDYFILE)],
        env={
            "PATH": os.environ["PATH"],
            "HOME": str(tmp_path),
            "XDG_DATA_HOME": str(tmp_path / "data"),
            "XDG_CONFIG_HOME": str(tmp_path / "config"),
            # A local name, so that Caddy signs the certificate itself.
            "DOMAIN": "localhost",
            "ACME_EMAIL": "ops@example.com",
            "CADDY_ADMIN": f"localhost:{_free_port()}",
            "CADDY_HTTP_PORT": str(http_port),
            "CADDY_HTTPS_PORT": str(https_port),
            "CONTROL_PLANE_UPSTREAM": control_plane,
            "DASHBOARD_UPSTREAM": dashboard,
        },
        stdout=log,
        stderr=log,
    )
    try:
        _wait_for(f"https://localhost:{https_port}/health", process)
        yield f"https://localhost:{https_port}", f"http://localhost:{http_port}"
    finally:
        process.terminate()
        process.wait(15)
        log.close()


@pytest.fixture
def trust_caddy(monkeypatch):
    """Production's two settings, with Caddy's address being loopback here."""
    monkeypatch.setattr(get_settings(), "trusted_proxies", "127.0.0.1,::1")
    monkeypatch.setattr(get_settings(), "proxy_secret", SECRET)


@pytest.fixture
def edge(tmp_path, trust_caddy):
    with _serve(_echo("control-plane")) as api, _serve(_echo("dashboard")) as web:
        with _caddy(tmp_path, api, web) as (https, http):
            with httpx.Client(base_url=https, verify=False) as client:
                yield client, http, tmp_path


def _raw_status(client: httpx.Client, path: str) -> tuple[int, str]:
    """curl, because httpx would clean the path before sending it."""
    result = subprocess.run(
        ["curl", "-sk", "--path-as-is", "-m", "10", "-w", "\n%{http_code}", f"{client.base_url}".rstrip("/") + path],
        capture_output=True,
        text=True,
        check=True,
    )
    body, _, status = result.stdout.rpartition("\n")
    return int(status), body


def test_routes_go_to_the_right_service(edge) -> None:
    client, http, _ = edge
    for path in ("/api/v1/agents", "/health", "/api/v1/hooks/razorpay/x"):
        assert client.get(path).json()["upstream"] == "control-plane", path
    for path in ("/", "/agents", "/api/proxy/agents", "/api/public/x", "/api", "/docs", "/openapi.json"):
        assert client.get(path).json()["upstream"] == "dashboard", path
    redirect = httpx.get(f"{http}/agents")
    assert redirect.status_code == 308 and redirect.headers["location"].startswith("https://localhost")


@pytest.mark.parametrize(
    "path",
    [
        "/internal",
        "/internal/v1/credentials",
        "/INTERNAL/v1/credentials",
        "//internal/v1/credentials",
        "/%69nternal/v1/credentials",
        "/internal%2fv1/credentials",
        "/api/v1/../../internal/v1/credentials",
        "/api/v1/%2e%2e/%2e%2e/internal/v1/credentials",
        "/api/v1/..%2f..%2finternal/v1/credentials",
        "/./internal/v1/credentials",
    ],
)
def test_internal_is_not_reachable(edge, path) -> None:
    client, _, _ = edge
    status, body = _raw_status(client, path)
    assert (status, body) == (404, ""), "an upstream answered"


def test_trusted_ip_chain_direct(edge) -> None:
    """Visitor -> Caddy -> API: forged headers never decide the address."""
    client, _, _ = edge
    for headers in ({}, FORGED, {**FORGED, "X-Proxy-Auth": SECRET}, {"X-Forwarded-For": "6.6.6.6, 7.7.7.7"}):
        seen = client.get("/api/v1/agents", headers=headers).json()
        assert seen["headers"]["x-forwarded-for"] in ("127.0.0.1", "::1")
        assert seen["client_ip"] in ("127.0.0.1", "::1")
        assert "6.6.6.6" not in json.dumps(seen["headers"])


def test_without_caddy_forwarded_headers_are_ignored(monkeypatch, trust_caddy) -> None:
    """A container other than Caddy cannot use them either."""
    monkeypatch.setattr(get_settings(), "trusted_proxies", "172.30.10.2")
    with _serve(_echo("control-plane")) as api:
        assert httpx.get(f"http://{api}/api/v1/x", headers=FORGED).json()["client_ip"] == "127.0.0.1"


def test_internal_proofs_are_stripped(edge) -> None:
    client, _, _ = edge
    proofs = {"X-Service-Token": "s", "X-Call-Token": "c", "X-Proxy-Auth": SECRET, "X-Middleware-Subrequest": "m"}
    for path in ("/api/v1/agents", "/agents"):
        received = client.get(path, headers={**proofs, "Authorization": "Bearer t"}).json()["headers"]
        assert not {name.lower() for name in proofs} & received.keys()
        assert received["authorization"] == "Bearer t"


def test_security_headers_on_every_answer(edge) -> None:
    client, _, _ = edge
    for path in ("/api/v1/agents", "/agents", "/internal"):
        headers = client.get(path).headers
        assert headers["strict-transport-security"].startswith("max-age=")
        assert headers.get_list("x-content-type-options") == ["nosniff"]
        assert headers.get_list("x-frame-options") == ["DENY"]
        assert "server" not in headers


def test_websocket_reaches_the_api(edge) -> None:
    import ssl

    import websockets

    client, _, _ = edge
    context = ssl.create_default_context()
    context.check_hostname, context.verify_mode = False, ssl.CERT_NONE

    async def go() -> dict:
        url = f"wss://localhost:{client.base_url.port}/api/v1/monitor/stream?ticket=single-use-ticket"
        async with websockets.connect(url, ssl=context, additional_headers=FORGED) as socket_:
            return json.loads(await socket_.recv())

    seen = asyncio.run(go())
    assert seen["upstream"] == "control-plane"
    assert seen["xff"] in ("127.0.0.1", "::1")


def test_access_log_has_no_secrets(edge) -> None:
    client, _, tmp_path = edge
    client.get("/api/v1/agents?ticket=single-use-ticket", headers={"Authorization": "Bearer user-jwt"})
    deadline = time.monotonic() + 5
    while "redacted" not in (log := (tmp_path / "caddy.log").read_text()) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert "/api/v1/agents?redacted" in log
    assert "single-use-ticket" not in log and "user-jwt" not in log


@pytest.mark.skipif(not NEXT.exists() and not REQUIRED, reason="dashboard/node_modules is not installed")
def test_trusted_ip_chain_through_the_dashboard(tmp_path, trust_caddy) -> None:
    """Visitor -> Caddy -> Next proxy -> API, with the real proxy route.

    ``next dev`` without Clerk keys skips only the sign-in; the address handling
    is the code production runs.
    """
    port = _free_port()
    with _serve(_echo("control-plane")) as api:
        log = (tmp_path / "next.log").open("wb")
        process = subprocess.Popen(
            [str(NEXT), "dev", "-p", str(port)],
            cwd=ROOT / "dashboard",
            env={
                "PATH": os.environ["PATH"],
                "HOME": os.environ.get("HOME", str(tmp_path)),
                "NEXT_TELEMETRY_DISABLED": "1",
                "CONTROL_PLANE_URL": f"http://{api}",
                "PROXY_SECRET": SECRET,
            },
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
        try:
            _wait_for(f"http://127.0.0.1:{port}/api/proxy/warm-up", process, 90)
            with _caddy(tmp_path, api, f"127.0.0.1:{port}") as (https, _):
                seen = httpx.get(
                    f"{https}/api/proxy/agents", headers=FORGED, verify=False, timeout=60
                ).json()
        finally:
            os.killpg(process.pid, signal.SIGTERM)
            process.wait(15)
            log.close()
    assert seen["path"] == "/api/v1/agents"
    assert seen["headers"]["x-proxy-auth"] == SECRET
    assert seen["headers"]["x-client-ip"] in ("127.0.0.1", "::1")
    assert seen["client_ip"] in ("127.0.0.1", "::1")
    assert "6.6.6.6" not in json.dumps(seen["headers"])
