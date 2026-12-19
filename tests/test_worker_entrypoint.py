"""The worker's entrypoint, from dispatch to report, on a fake LiveKit room.

The plan comes through the real control plane client, and the engine is the real
one with fake providers. Only LiveKit and the monitor socket are replaced.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from types import SimpleNamespace

import httpx
import pytest
from livekit import rtc

from core.config.prompt import NON_NEGOTIABLE
from tests import fakes
from tests.fakes import tone
from tests.test_engine import (  # noqa: F401 - _clean_state is an autouse fixture
    _clean_state,
    build_config,
    wait_for,
)
from worker import agent as worker
from worker import transport as lk
from worker.bridge import ControlPlaneClient

GREETING = "Hello, this is a test."
DISCLOSURE = "This is an AI assistant calling for Asha."
BRIEF = "# This call (authoritative)\nAsk for two kilos of rice."
STATUS = "sip.callStatus"


class FakeRoom(rtc.EventEmitter):
    """The parts of ``rtc.Room`` we use, which deliver events the same way.

    As in the SDK, a participant's attributes are updated before the event.
    """

    def __init__(self) -> None:
        super().__init__()
        self.name = "call-x"
        self.remote_participants: dict[str, SimpleNamespace] = {}
        self.local_participant = SimpleNamespace(publish_track=self._publish)
        self.while_publishing = lambda: None

    async def _publish(self, *_args) -> None:
        await asyncio.sleep(0)
        self.while_publishing()

    def join(self, attributes: dict[str, str], *, audio: bool = True) -> SimpleNamespace:
        callee = SimpleNamespace(
            identity="caller-1",
            attributes=dict(attributes),
            kind=rtc.ParticipantKind.PARTICIPANT_KIND_SIP,
            track_publications={},
        )
        self.remote_participants[callee.identity] = callee
        self.emit("participant_connected", callee)
        if audio:
            track = SimpleNamespace(kind=rtc.TrackKind.KIND_AUDIO)
            callee.track_publications["t"] = SimpleNamespace(track=track, kind=track.kind)
            self.emit("track_subscribed", track, callee.track_publications["t"], callee)
        return callee

    def set_status(self, callee: SimpleNamespace, status: str) -> None:
        callee.attributes[STATUS] = status
        self.emit("participant_attributes_changed", {STATUS: status}, callee)

    def leave(self) -> None:
        _, callee = self.remote_participants.popitem()
        self.emit("participant_disconnected", callee)


class FakeAudioStream:
    """Somebody, or the network's ringback tone, sending sound without a break."""

    def __init__(self, *_args, **_kwargs) -> None:
        self._frame = SimpleNamespace(data=tone(20), sample_rate=lk.INPUT_RATE)

    async def __aiter__(self):
        while True:
            yield SimpleNamespace(frame=self._frame)
            await asyncio.sleep(0.02)

    async def aclose(self) -> None: ...


class FakeAudioSource:
    queued_duration = 0.0

    def __init__(self, *_args) -> None: ...

    async def capture_frame(self, _frame) -> None:
        await asyncio.sleep(0.005)

    def clear_queue(self) -> None: ...

    async def aclose(self) -> None: ...


class FakeReporter:
    results: list[dict] = []

    def __init__(self, *_args, **_kwargs) -> None: ...

    async def _nothing(self, *_args) -> None: ...

    start = attach = report_vad_final = aclose = _nothing

    async def report_call_ended(self, _call_id, result) -> None:
        self.results.append(result)


class Call:
    """One job, run by the real entrypoint."""

    def __init__(self, monkeypatch, direction: str, **plan) -> None:
        self.room = FakeRoom()
        self.deleted: list[str] = []
        self.sessions: list = []
        self.inbound = direction == "inbound"
        self.plan = {
            "call_id": "c1",
            "workspace_id": "w",
            "purpose": "service",
            "timezone": "Asia/Kolkata",
            "phone": "",
            "direction": direction,
            "agent_config": build_config().model_dump(mode="json"),
            # A newer control plane may send fields this worker does not know.
            "added_later": 1,
            **plan,
        }
        FakeReporter.results = []
        ControlPlaneClient._credentials = None

        async def delete_room(request):
            self.deleted.append(request.room)

        async def nothing(*_args, **_kwargs):
            return None

        def session(*args, **kwargs):
            self.sessions.append(real_session(*args, **kwargs))
            return self.sessions[-1]

        real_session = worker.VoiceSession
        api = SimpleNamespace(room=SimpleNamespace(delete_room=delete_room), aclose=nothing)
        monkeypatch.setattr(worker, "VoiceSession", session)
        monkeypatch.setattr(worker, "MonitorReporter", FakeReporter)
        monkeypatch.setattr(worker, "SHUTDOWN_GRACE_S", 0)
        monkeypatch.setattr(worker.api, "LiveKitAPI", lambda **_: api)
        monkeypatch.setattr(
            worker,
            "ControlPlaneClient",
            lambda url, token: ControlPlaneClient(
                url, token, transport=httpx.MockTransport(self._control_plane)
            ),
        )
        monkeypatch.setattr(lk.rtc, "AudioStream", FakeAudioStream)
        monkeypatch.setattr(lk.rtc, "AudioSource", FakeAudioSource)
        monkeypatch.setattr(
            lk.rtc, "LocalAudioTrack", SimpleNamespace(create_audio_track=lambda *_: None)
        )

        metadata = "" if self.inbound else json.dumps({"call_id": "c1", "call_token": "t"})
        self._ctx = SimpleNamespace(
            connect=nothing,
            job=SimpleNamespace(metadata=metadata),
            room=self.room,
            shutdown=lambda reason: None,
        )

    def _control_plane(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/internal/v1")
        if path == "/credentials":
            keys = {f"{who}_{kind}": "k" for who in ("fake", "backup") for kind in ("stt", "tts", "llm")}
            return httpx.Response(200, json={"credentials": keys})
        if path == "/numbers/inbound/resolve":
            return httpx.Response(200, json={"plan": self.plan, "call_token": "t"})
        assert path == "/calls/c1/plan"
        return httpx.Response(200, json=self.plan)

    @property
    def session(self):
        return self.sessions[0]

    @contextlib.asynccontextmanager
    async def running(self):
        """The call; the callee hangs up at the end, if they are still there."""
        task = asyncio.create_task(worker.entrypoint(self._ctx))
        try:
            yield task
            if self.room.remote_participants:
                self.room.leave()
            await asyncio.wait_for(task, timeout=10)
        finally:
            task.cancel()

    @property
    def result(self) -> dict:
        (result,) = FakeReporter.results
        return result


def spoken(text: str) -> bool:
    return text in fakes.FakeTTS.spoken


# --------------------------------------------------------------------------- #
#  What each kind of plan does
# --------------------------------------------------------------------------- #


async def test_outbound_waits_for_the_answer_then_speaks_the_plans_message(monkeypatch):
    call = Call(monkeypatch, "outbound", first_message=DISCLOSURE, extra_context=BRIEF)
    async with call.running():
        # Ringing, with the ringback tone arriving as audio.
        callee = call.room.join({STATUS: "dialing"})
        assert await wait_for(lambda: call.sessions)
        call.room.set_status(callee, "ringing")
        await asyncio.sleep(0.5)
        assert call.session.answered_at is None
        assert fakes.FakeTTS.spoken == []

        call.room.set_status(callee, "active")
        assert await wait_for(lambda: spoken(DISCLOSURE))
        assert not spoken(GREETING)
        assert not call.session.first_message_interruptible
        assert call.session.tools.context.metadata["timezone"] == "Asia/Kolkata"
        prompt = call.session.context.system_prompt
        assert prompt.index(BRIEF) < prompt.index(NON_NEGOTIABLE.strip())
    assert call.result["status"] == "completed"


@pytest.mark.parametrize("direction", ["inbound", "web"])
@pytest.mark.parametrize("first_message", [None, DISCLOSURE])
async def test_a_caller_who_is_already_there_is_greeted_without_an_answer(
    monkeypatch, direction, first_message
):
    call = Call(monkeypatch, direction, first_message=first_message, extra_context=BRIEF)
    # LiveKit reports an inbound caller as ``ringing`` until they hear our audio.
    sip = {"sip.trunkPhoneNumber": "+911140000000", STATUS: "ringing"}
    call.room.join(sip if direction == "inbound" else {})
    async with call.running():
        assert await wait_for(lambda: spoken(first_message or GREETING))
        assert await wait_for(lambda: call.session.answered_at is not None)
        # The flag is about the plan's message: the agent's own is interruptible.
        assert call.session.first_message_interruptible is (first_message is None)
        assert BRIEF in call.session.context.system_prompt
    assert call.result["status"] == "completed"
    assert call.deleted == []


async def test_an_interruptible_plan_message_stays_interruptible(monkeypatch):
    call = Call(
        monkeypatch, "web", first_message=DISCLOSURE, first_message_interruptible=True
    )
    call.room.join({})
    async with call.running():
        assert await wait_for(lambda: spoken(DISCLOSURE))
        assert call.session.first_message_interruptible


# --------------------------------------------------------------------------- #
#  When ``active`` arrives
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("when", ["before the job", "before the listener", "on joining late"])
async def test_an_answer_the_listener_never_hears_about_still_counts(monkeypatch, when):
    """No ``participant_attributes_changed`` reaches us in any of these."""
    call = Call(monkeypatch, "outbound")
    if when == "before the job":
        call.room.join({STATUS: "active"})
    elif when == "before the listener":
        callee = call.room.join({STATUS: "ringing"})
        call.room.while_publishing = lambda: call.room.set_status(callee, "active")
    async with call.running():
        if when == "on joining late":
            assert await wait_for(lambda: call.sessions)
            await asyncio.sleep(0.2)
            assert fakes.FakeTTS.spoken == []
            call.room.join({STATUS: "active"}, audio=False)
        assert await wait_for(lambda: spoken(GREETING))


@pytest.mark.parametrize("status", ["ringing", None, "nobody joined"])
async def test_a_call_that_never_becomes_active_fails_in_bounded_time(monkeypatch, caplog, status):
    monkeypatch.setattr(worker, "ANSWER_TIMEOUT_S", 0.5)
    call = Call(monkeypatch, "outbound")
    if status != "nobody joined":
        # Audio flows throughout. It must not be taken for an answer.
        call.room.join({STATUS: status} if status else {})
    async with call.running() as task:
        await asyncio.wait_for(asyncio.shield(task), timeout=5)

    assert fakes.FakeTTS.spoken == []
    assert call.session.answered_at is None
    assert call.deleted == ["call-x"]  # hangs up on whoever is there
    assert call.result["status"] == "failed"
    seen = "ringing" if status == "ringing" else "never reported"
    assert f"sip.callStatus: {seen}" in call.result["error"]
    assert "not answered within" in caplog.text


async def test_a_callee_who_declines_is_not_a_completed_call(monkeypatch):
    call = Call(monkeypatch, "outbound")
    async with call.running():
        assert await wait_for(lambda: call.sessions)
        await asyncio.sleep(0.2)
        call.room.join({STATUS: "ringing"}, audio=False)
        await asyncio.sleep(0.2)
    assert call.result["status"] == "failed"
    assert "before it was answered (sip.callStatus: ringing)" in call.result["error"]


async def test_the_answer_timeout_leaves_an_answered_call_alone(monkeypatch):
    monkeypatch.setattr(worker, "ANSWER_TIMEOUT_S", 0.5)
    call = Call(monkeypatch, "outbound")
    call.room.join({STATUS: "active"})
    async with call.running() as task:
        assert await wait_for(lambda: spoken(GREETING))
        await asyncio.sleep(0.8)
        assert not task.done()
    assert call.result["status"] == "completed"
    assert call.deleted == []
