"""VAD debugger, end to end: detector → recorder → HTTP → storage → API.

Separate module from ``test_vad_telemetry`` because this one needs the
throwaway database (created per process by tests/conftest.py).

What this proves that unit tests cannot: the bytes a worker would actually
send survive the wire, the round trip through Postgres, and the read API, and
still describe the same decisions the detector made.
"""

from __future__ import annotations

import os
import random
import struct
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# The throwaway Postgres database is created by tests/conftest.py.
os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402

from control_plane.db.session import init_db  # noqa: E402
from control_plane.main import app  # noqa: E402
from core.config.schemas import AgentConfig  # noqa: E402
from core.engine.vad import EnergyVAD  # noqa: E402
from core.telemetry.vad_trace import VADTraceRecorder  # noqa: E402

API = "/api/v1"
CALL_TOKEN = "test-call-token"
WORKER = {"X-Service-Token": os.environ["SERVICE_TOKEN"], "X-Call-Token": CALL_TOKEN}
_db_ready = False


@pytest.fixture(autouse=True)
async def _database():
    global _db_ready
    if not _db_ready:
        await init_db()
        _db_ready = True
    yield


@pytest.fixture
async def client():
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        yield ac


async def _make_call(client: AsyncClient) -> str:
    config = AgentConfig(name="VAD probe").model_dump(mode="json")
    agent = await client.post(
        f"{API}/agents", json={"name": "VAD probe", "description": "", "config": config}
    )
    assert agent.status_code == 201, agent.text

    # Straight to the DB: the launcher would try to reach LiveKit, and this
    # test is about telemetry, not telephony.
    from control_plane.db.models import DEFAULT_WORKSPACE_ID, Call
    from control_plane.db.session import session_scope
    from control_plane.security.calltoken import hash_call_token

    async with session_scope() as session:
        call = Call(
            workspace_id=DEFAULT_WORKSPACE_ID,
            agent_id=agent.json()["id"],
            status="completed",
            direction="inbound",
            call_token_hash=hash_call_token(CALL_TOKEN),
        )
        session.add(call)
        await session.flush()
        return call.id


def _trace(*, frames: int = 900, seed: int = 21):
    """Run the real detector over synthetic audio and seal a real trace."""
    rnd = random.Random(seed)
    vad = EnergyVAD.from_sensitivity(0.5)
    rec = VADTraceRecorder(
        call_id="x", agent_id="a", config=vad.config_snapshot(), frame_ms=20.0
    )
    for i in range(frames):
        amp = 6000 if (i // 40) % 3 == 1 else 200
        pcm = b"".join(
            struct.pack("<h", max(-32768, min(32767, int(rnd.gauss(0, amp)))))
            for _ in range(320)
        )
        rec.record(vad.process(pcm), agent_audible=(i // 40) % 3 == 2)
    rec.flush()
    return rec, vad


async def _upload(client: AsyncClient, call_id: str, rec: VADTraceRecorder) -> dict:
    body = {"header": rec.header(), "chunks": [c.to_wire() for c in rec.drain_chunks()]}
    resp = await client.post(
        f"/internal/v1/calls/{call_id}/vad/chunks", json=body, headers=WORKER
    )
    assert resp.status_code == 202, resp.text
    return resp.json()


# --------------------------------------------------------------------------- #


async def test_full_roundtrip_reconstructs_the_timeline(client: AsyncClient) -> None:
    call_id = await _make_call(client)
    rec, vad = _trace()
    expected_frames = rec.frame_index

    await _upload(client, call_id, rec)

    overview = (await client.get(f"{API}/calls/{call_id}/vad")).json()
    assert overview["available"] is True
    assert overview["frame_count"] == expected_frames
    assert overview["dropped_chunks"] == 0

    # Phase 17: the configuration that ran must come back byte for byte.
    assert overview["config"]["start_ratio"] == vad.start_ratio
    assert overview["config"]["continue_ratio"] == vad.continue_ratio
    assert overview["config"]["min_energy"] == vad.min_energy
    assert overview["config"]["onset_frames"] == vad.onset_frames
    assert overview["config"]["hangover_frames"] == vad.hangover_frames
    assert overview["algorithm"] == "energy-adaptive-floor"
    assert overview["config_version"] >= 1

    summary = overview["summary"]
    assert summary["frames"] == expected_frames
    assert summary["segments"] > 0
    assert summary["speech_ms"] > 0


async def test_series_downsamples_and_frames_do_not(client: AsyncClient) -> None:
    call_id = await _make_call(client)
    rec, _ = _trace(frames=3_000, seed=22)
    await _upload(client, call_id, rec)

    wide = (await client.get(f"{API}/calls/{call_id}/vad/series?max_points=200")).json()
    assert wide["bucketed"] is True
    assert len(wide["points"]) <= 200
    assert wide["resolution_ms"] > 20.0

    # Zoom into two seconds: same endpoint, now at full resolution.
    zoom = (
        await client.get(f"{API}/calls/{call_id}/vad/series?from_ms=10000&to_ms=12000")
    ).json()
    assert zoom["bucketed"] is False
    assert zoom["resolution_ms"] == 20.0
    assert all(10000 <= p["t"] <= 12000 for p in zoom["points"])


async def test_frames_endpoint_returns_the_why(client: AsyncClient) -> None:
    """The inspector's payload: every field needed to explain one decision."""
    call_id = await _make_call(client)
    rec, vad = _trace(seed=23)
    await _upload(client, call_id, rec)

    body = (
        await client.get(f"{API}/calls/{call_id}/vad/frames?from_ms=0&to_ms=4000")
    ).json()
    frames = body["frames"]
    assert frames

    for f in frames:
        assert set(f) >= {
            "t", "e", "nf", "snr", "r", "ep", "sp", "sc", "sa", "s1", "s0",
            "ag", "cs", "cq", "st",
        }
        # The reported thresholds must be the ones the detector compared.
        assert f["ep"] == (f["e"] >= body["config"]["min_energy"] - 1e-9)
        assert f["r"] in (vad.start_ratio, vad.continue_ratio)

    starts = [f for f in frames if f["s1"]]
    assert starts, "no speech onset in the window"
    for f in starts:
        assert f["cs"] >= vad.onset_frames


async def test_frames_endpoint_refuses_an_unbounded_window(client: AsyncClient) -> None:
    call_id = await _make_call(client)
    rec, _ = _trace(frames=3_000, seed=24)
    await _upload(client, call_id, rec)

    resp = await client.get(f"{API}/calls/{call_id}/vad/frames?from_ms=0&to_ms=99999999")
    assert resp.status_code == 400
    assert "series" in resp.json()["detail"]


async def test_repeated_upload_does_not_duplicate(client: AsyncClient) -> None:
    """A worker retrying after a timeout must not corrupt the timeline."""
    call_id = await _make_call(client)
    rec, _ = _trace(frames=600, seed=25)

    chunks = [c.to_wire() for c in rec.drain_chunks()]
    body = {"header": rec.header(), "chunks": chunks}

    first = await client.post(
        f"/internal/v1/calls/{call_id}/vad/chunks", json=body, headers=WORKER
    )
    again = await client.post(
        f"/internal/v1/calls/{call_id}/vad/chunks", json=body, headers=WORKER
    )
    assert first.status_code == again.status_code == 202
    assert first.json()["frames"] == again.json()["frames"]


async def test_chunks_for_an_unknown_call_are_refused(client: AsyncClient) -> None:
    """Same answer as a wrong token, so call ids cannot be probed."""
    rec, _ = _trace(frames=100, seed=26)
    resp = await client.post(
        "/internal/v1/calls/does-not-exist/vad/chunks",
        headers=WORKER,
        json={"header": rec.header(), "chunks": [c.to_wire() for c in rec.drain_chunks()]},
    )
    assert resp.status_code == 401


async def test_call_without_a_trace_reports_unavailable(client: AsyncClient) -> None:
    call_id = await _make_call(client)
    body = (await client.get(f"{API}/calls/{call_id}/vad")).json()
    assert body["available"] is False


async def test_unknown_call_is_404(client: AsyncClient) -> None:
    assert (await client.get(f"{API}/calls/nope/vad")).status_code == 404


async def test_issues_and_segments_are_served(client: AsyncClient) -> None:
    call_id = await _make_call(client)
    rec, _ = _trace(frames=3_000, seed=27)
    await _upload(client, call_id, rec)

    overview = (await client.get(f"{API}/calls/{call_id}/vad")).json()
    assert isinstance(overview["issues"], list)

    segments = (await client.get(f"{API}/calls/{call_id}/vad/segments")).json()["segments"]
    assert segments
    assert all(s["end_ms"] >= s["start_ms"] for s in segments)
    # Speech during agent playback is recorded per frame, so echo correlation
    # is answerable from storage alone.
    assert any(s["agent_audible_frames"] >= 0 for s in segments)


async def test_purge_removes_the_trace(client: AsyncClient) -> None:
    call_id = await _make_call(client)
    rec, _ = _trace(frames=300, seed=28)
    await _upload(client, call_id, rec)

    assert (await client.get(f"{API}/calls/{call_id}/vad")).json()["available"] is True
    assert (await client.delete(f"{API}/calls/{call_id}/vad")).status_code == 204
    assert (await client.get(f"{API}/calls/{call_id}/vad")).json()["available"] is False
