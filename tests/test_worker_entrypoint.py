"""The worker's entrypoint, from dispatch to report, on a fake LiveKit room.

The plan comes through the real control plane client, and the engine is the real
one with fake providers. Only LiveKit and the monitor socket are replaced.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from livekit import rtc

from core.config.prompt import NON_NEGOTIABLE
from core.config.schemas import ProviderLink, ToolConfig
from core.engine.events import EventType
from core.engine.tools import BUILTIN_TOOL_CONFIGS
from core.providers.base import ToolCall
from core.providers.registry import DictCredentialResolver
from tests import fakes
from tests.fakes import tone
from tests.test_engine import (  # noqa: F401 - _clean_state is an autouse fixture
    _clean_state,
    build_config,
    wait_for,
)
from worker import agent as worker
from worker import line as worker_line
from worker import transport as lk
from worker.bridge import ControlPlaneClient
from worker.delivery import Delivery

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

    def leave(self, reason: int | None = None) -> None:
        _, callee = self.remote_participants.popitem()
        callee.disconnect_reason = reason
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
    played_ms = 0.0

    def __init__(self, *_args) -> None: ...

    async def capture_frame(self, frame) -> None:
        await asyncio.sleep(0.005)
        FakeAudioSource.played_ms += frame.samples_per_channel / frame.sample_rate * 1000

    def clear_queue(self) -> None: ...

    async def aclose(self) -> None: ...


class FakeReporter:
    results: list[dict] = []

    def __init__(self, *_args, delivery, **_kwargs) -> None:
        self.delivery = delivery

    async def _nothing(self, *_args) -> None: ...

    start = attach = report_vad_final = aclose = _nothing

    async def report_call_ended(self, _call_id, result) -> None:
        self.results.append(result)
        await self.delivery.send("c1", "t", "ended", result)


class Call:
    """One job, run by the real entrypoint."""

    def __init__(self, monkeypatch, direction: str, **plan) -> None:
        self.room = FakeRoom()
        #: ``(kind, body)`` of every report the control plane was sent.
        self.reports: list[tuple[str, dict]] = []
        #: ``(call token, body)`` of every connector tool run.
        self.tool_requests: list[tuple[str, dict]] = []
        self._spool = tempfile.TemporaryDirectory()
        self.spool = Path(self._spool.name)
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
        FakeAudioSource.played_ms = 0.0
        ControlPlaneClient._credentials = None

        async def delete_room(request):
            self.deleted.append(request.room)
            if self.room.remote_participants:
                asyncio.get_running_loop().call_soon(self.room.leave, rtc.DisconnectReason.ROOM_DELETED)
            self.played_at_hangup = FakeAudioSource.played_ms
            self.reported_at_hangup = bool(FakeReporter.results)
            self.spooled_at_hangup = self.spooled()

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
        monkeypatch.setattr(
            worker,
            "Delivery",
            lambda url, token, _dir: Delivery(
                url, token, self.spool, transport=httpx.MockTransport(self._control_plane)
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
        if path == "/tools/execute":
            self.tool_requests.append((request.headers["X-Call-Token"], json.loads(request.content)))
            return httpx.Response(200, json={"status": "ok", "content": "Two meetings today."})
        if request.method == "POST":
            kind = path.removeprefix("/calls/c1/")
            assert kind in ("started", "not-answered", "heartbeat", "ended")
            self.reports.append((kind, json.loads(request.content)))
            return httpx.Response(200, json={"status": "recorded"})
        assert path == "/calls/c1/plan"
        return httpx.Response(200, json=self.plan)

    def spooled(self) -> list[str]:
        return sorted(p.name for p in self.spool.glob("*"))

    @property
    def final(self) -> tuple[str, dict]:
        """The one report that ends the call."""
        (report,) = [r for r in self.reports if r[0] in ("ended", "not-answered")]
        assert self.spooled() == []
        return report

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
        kind, body = self.final
        assert kind == "ended"
        return body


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
    monkeypatch.setattr(worker_line, "ANSWER_TIMEOUT_S", 0.5)
    call = Call(monkeypatch, "outbound")
    if status != "nobody joined":
        # Audio flows throughout. It must not be taken for an answer.
        call.room.join({STATUS: status} if status else {})
    async with call.running() as task:
        await asyncio.wait_for(asyncio.shield(task), timeout=5)

    assert fakes.FakeTTS.spoken == []
    assert call.session.answered_at is None
    assert call.deleted == ["call-x"]  # hangs up on whoever is there
    kind, body = call.final
    assert (kind, body["reason"]) == ("not-answered", "timeout")
    assert call.spooled_at_hangup == ["c1.not-answered.json"]
    seen = "ringing" if status == "ringing" else "never reported"
    assert f"not answered (timeout; sip.callStatus: {seen})" in caplog.text


async def test_a_callee_who_declines_is_not_a_completed_call(monkeypatch):
    call = Call(monkeypatch, "outbound")
    async with call.running():
        assert await wait_for(lambda: call.sessions)
        await asyncio.sleep(0.2)
        call.room.join({STATUS: "ringing"}, audio=False)
        await asyncio.sleep(0.2)
        call.room.leave(rtc.DisconnectReason.USER_REJECTED)
    kind, body = call.final
    assert (kind, body["reason"]) == ("not-answered", "USER_REJECTED")


async def test_the_answer_timeout_leaves_an_answered_call_alone(monkeypatch):
    monkeypatch.setattr(worker_line, "ANSWER_TIMEOUT_S", 0.5)
    call = Call(monkeypatch, "outbound")
    call.room.join({STATUS: "active"})
    async with call.running() as task:
        assert await wait_for(lambda: spoken(GREETING))
        await asyncio.sleep(0.8)
        assert not task.done()
    assert call.result["status"] == "completed"
    assert call.deleted == []


# --------------------------------------------------------------------------- #
#  Hanging up
# --------------------------------------------------------------------------- #

CLOSING = "Thank you for your time. Goodbye."


async def ended_by_the_engine(call: Call) -> None:
    async with call.running() as task:
        await asyncio.wait_for(asyncio.shield(task), timeout=20)


@pytest.mark.parametrize("cause", ["silence", "max_duration", "end_call"])
async def test_the_callee_is_hung_up_on_once_the_closing_line_has_played(monkeypatch, cause):
    config = build_config(end_call_message=CLOSING, tools=[BUILTIN_TOOL_CONFIGS["end_call"]])
    if cause == "silence":
        config.turn_detection.silence_timeout_ms = 1_000
        config.turn_detection.max_silence_prompts = 0
    call = Call(monkeypatch, "outbound", agent_config=config.model_dump(mode="json"))
    call.room.join({STATUS: "active"}, audio=False)

    async def steer() -> None:
        assert await wait_for(lambda: spoken(GREETING))
        # Each utterance counts from zero, so what is left is the closing line.
        call.session.events.subscribe(
            EventType.AGENT_SPEECH_STARTED, lambda _: setattr(FakeAudioSource, "played_ms", 0.0)
        )
        if cause == "max_duration":
            call.session.answered_at -= 1_000
            call.session.metrics.started_at -= 1_000
        elif cause == "end_call":
            fakes.FakeLLM.next_tool_calls = [ToolCall("t1", "end_call", {})]
            assert await wait_for(lambda: call.session.state.value == "listening")
            await call.session._on_turn_committed("Bye.", "test", None)

    steering = asyncio.create_task(steer())
    await ended_by_the_engine(call)
    await steering

    assert spoken(CLOSING)
    assert call.deleted == ["call-x"]
    assert call.played_at_hangup >= call.session._pushed_audio_ms - 20
    assert not call.reported_at_hangup, "a slow control plane must not keep the callee waiting"
    assert call.spooled_at_hangup == ["c1.ended.json"], "the report is safe before the room goes"
    assert call.result["status"] == "completed"


async def test_a_session_that_cannot_start_hangs_up_while_ringing(monkeypatch):
    monkeypatch.setattr(worker, "EnvCredentialResolver", lambda: DictCredentialResolver({}))
    config = build_config()
    config.llm.links = [ProviderLink(provider="openai")]  # nobody has a key for it
    call = Call(monkeypatch, "outbound", agent_config=config.model_dump(mode="json"))
    call.room.join({STATUS: "ringing"})
    await ended_by_the_engine(call)
    # One report: the room going away must not make it "not answered" as well.
    assert call.deleted == ["call-x"] and call.result["status"] == "failed"


@pytest.mark.parametrize("accepted", [True, False])
async def test_a_transferred_caller_is_left_alone(monkeypatch, accepted):
    """The engine still ends, here by its time limit, but the room stays."""
    config = build_config(
        transfer_number="+911140000001", tools=[BUILTIN_TOOL_CONFIGS["transfer_call"]]
    )
    call = Call(monkeypatch, "inbound", agent_config=config.model_dump(mode="json"))

    async def transfer(_self, _destination):
        return accepted

    monkeypatch.setattr(lk.LiveKitTransport, "transfer", transfer)
    call.room.join({"sip.trunkPhoneNumber": "+911140000000", STATUS: "active"})

    async def steer() -> None:
        assert await wait_for(lambda: spoken(GREETING))
        fakes.FakeLLM.next_tool_calls = [ToolCall("t1", "transfer_call", {})]
        await call.session._on_turn_committed("A person please.", "test", None)
        assert await wait_for(lambda: fakes.FakeLLM.calls > 0)
        call.session.answered_at -= 1_000
        call.session.metrics.started_at -= 1_000

    steering = asyncio.create_task(steer())
    await ended_by_the_engine(call)
    await steering
    assert call.deleted == ([] if accepted else ["call-x"])
    assert call.result["status"] == ("transferred" if accepted else "completed")


async def test_a_room_that_cannot_be_deleted_does_not_hold_up_the_report(monkeypatch):
    monkeypatch.setattr(worker, "DELETE_ROOM_S", 0.1)
    monkeypatch.setattr(worker_line, "ANSWER_TIMEOUT_S", 0.3)
    call = Call(monkeypatch, "outbound")
    call.room.join({STATUS: "ringing"})

    async def hang(_request):
        await asyncio.Event().wait()

    monkeypatch.setattr(worker.api.LiveKitAPI(), "room", SimpleNamespace(delete_room=hang))
    await ended_by_the_engine(call)
    assert call.final[0] == "not-answered"


async def test_an_answered_call_reports_when(monkeypatch):
    call = Call(monkeypatch, "outbound")
    call.room.join({STATUS: "active"})
    async with call.running():
        assert await wait_for(lambda: spoken(GREETING))
    (started,) = [body for kind, body in call.reports if kind == "started"]
    # Epoch seconds, by the same clock as the engine's.
    assert call.result["answered_at"] == started["answered_at"]
    assert started["answered_at"] == pytest.approx(call.session.answered_at, abs=1)


async def test_the_plans_time_limit_applies(monkeypatch):
    long, short = build_config(max_call_duration_s=600), build_config(max_call_duration_s=40)
    for config, expected in ((long, 60), (short, 40)):
        fakes.reset_fakes()
        call = Call(monkeypatch, "web", agent_config=config.model_dump(mode="json"), max_duration_s=60)
        call.room.join({})
        async with call.running():
            assert await wait_for(lambda: call.sessions)
            assert call.session.config.max_call_duration_s == expected


async def test_key_presses_reach_the_idle_clock_without_the_digit(monkeypatch):
    call = Call(monkeypatch, "web")
    caller = call.room.join({})
    async with call.running():
        assert await wait_for(lambda: spoken(GREETING))
        noted = []
        monkeypatch.setattr(call.session, "note_keypress", lambda *args: noted.append(args))
        call.room.emit("sip_dtmf_received", SimpleNamespace(digit="7", participant=caller))
        stranger = SimpleNamespace(identity="someone-else")
        call.room.emit("sip_dtmf_received", SimpleNamespace(digit="8", participant=stranger))
        assert noted == [()]


@pytest.mark.parametrize("direction", ["outbound", "inbound", "web"])
async def test_a_connector_tool_in_the_plan_reaches_the_control_plane(monkeypatch, direction):
    tool = ToolConfig(
        kind="connector", name="gcal.list_events", connector_tool="gcal.list_events",
        description="List.", json_schema={"type": "object", "properties": {}},
    )
    config = build_config(tools=[tool]).model_dump(mode="json")
    call = Call(monkeypatch, direction, agent_config=config)
    call.room.join({"sip.trunkPhoneNumber": "+911140000000", STATUS: "active"})
    async with call.running():
        assert await wait_for(lambda: spoken(GREETING))
        assert await wait_for(lambda: call.session.state.value == "listening")
        (schema,) = call.session.tools.schemas()
        name = schema.get("name") or schema["function"]["name"]
        fakes.FakeLLM.next_tool_calls = [ToolCall("t1", name, {})]
        await call.session._on_turn_committed("What is on today?", "test", None)
        assert await wait_for(lambda: "Two meetings today." in str(fakes.FakeLLM.last_messages))
    ((token, body),) = call.tool_requests
    assert token == "t" and (body["call_id"], body["tool"]) == ("c1", "gcal.list_events")
