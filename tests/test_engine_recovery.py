"""What a call survives: a dropped STT socket, a superseded silence prompt, PIN entry."""

from __future__ import annotations

import asyncio
import json
import time

import pytest
from aiohttp import web

from core.config.schemas import ProviderChain, ProviderLink
from core.engine import session as engine
from core.engine.events import EventType
from core.engine.session import SessionState, VoiceSession
from core.providers.registry import DictCredentialResolver
from core.sim import (
    Do,
    HangUp,
    Interrupt,
    Latency,
    Press,
    Say,
    ScriptedAgent,
    ScriptedCaller,
    Silence,
    SimCall,
    run_virtual,
    sim_agent_config,
)
from tests import fakes
from tests.fakes import FakeSTTStream, quiet, speech
from tests.test_engine import (  # noqa: F401 - _clean_state is an autouse fixture
    _clean_state,
    build_config,
    feed,
    wait_for,
)


KEYS = [f"{who}_{kind}" for who in ("fake", "backup") for kind in ("stt", "tts", "llm")]


def sim(steps, *, brain=None, latency=None, **kwargs) -> SimCall:
    config = kwargs.pop("config", None) or sim_agent_config()
    caller = ScriptedCaller(steps)
    return SimCall(config, brain or ScriptedAgent(), caller, latency=latency, **kwargs)


def prompts(result) -> list[str]:
    return [e.data["action"] for e in result.of_type(EventType.SILENCE_TIMEOUT)]


# --------------------------------------------------------------------------- #
#  The STT socket, with the real adapters against a local server
# --------------------------------------------------------------------------- #


class SttServer:
    """Speaks enough of each protocol. Closes a socket idle for ``idle_s``."""

    def __init__(self, idle_s: float) -> None:
        self.idle_s = idle_s
        #: One entry per connection: the provider and the audio frames received.
        self.connections: list[tuple[str, list[int]]] = []
        self.reject: set[str] = set()

    async def handle(self, request: web.Request) -> web.WebSocketResponse:
        provider = request.match_info["provider"]
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        frames: list[int] = []
        self.connections.append((provider, frames))
        if provider == "sarvam":
            await ws.send_json({"event": "session.begin", "request_id": "r"})
        while provider not in self.reject:
            try:
                msg = await ws.receive(timeout=self.idle_s)
            except asyncio.TimeoutError:
                break
            if msg.type not in (web.WSMsgType.TEXT, web.WSMsgType.BINARY):
                break
            if msg.type is web.WSMsgType.TEXT and "audio_input" not in msg.data:
                break  # a goodbye
            frames.append(len(msg.data))
            if len(frames) == 1:
                await ws.send_str(json.dumps(self.transcript(provider, len(self.connections))))
        await ws.close(code=1008 if provider == "sarvam" else 1011)
        return ws

    @staticmethod
    def transcript(provider: str, number: int) -> dict:
        text = f"hello number {number}"
        if provider == "sarvam":
            return {"event": "transcript.final", "text": text}
        if provider == "assemblyai":
            return {"type": "Turn", "transcript": text, "end_of_turn": True, "turn_is_formatted": True}
        return {
            "type": "Results", "is_final": True, "speech_final": True,
            "channel": {"alternatives": [{"transcript": text}]},
        }


@pytest.fixture
async def stt_server(monkeypatch):
    from core.providers.stt import assemblyai, deepgram, sarvam

    server = SttServer(idle_s=0.4)
    app = web.Application()
    app.router.add_get("/{provider}", server.handle)
    runner = web.AppRunner(app, shutdown_timeout=0.1)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    for module, name in ((deepgram, "deepgram"), (sarvam, "sarvam"), (assemblyai, "assemblyai")):
        monkeypatch.setattr(module, "_WS_URL", f"http://127.0.0.1:{port}/{name}")
    yield server
    await runner.cleanup()


def real_stt_session(*providers: str) -> VoiceSession:
    config = build_config(first_message="", wait_for_greeting=True)
    config.stt = ProviderChain(links=[ProviderLink(provider=p) for p in providers])
    keys = {"fake_tts": "k", "fake_llm": "k", "backup_tts": "k", "backup_llm": "k"}
    return VoiceSession("stt", config, DictCredentialResolver({**keys, **dict.fromkeys(providers, "k")}))


@pytest.mark.parametrize("provider", ["deepgram", "sarvam", "assemblyai"])
async def test_a_socket_closed_for_idleness_is_replaced_when_audio_returns(
    stt_server, monkeypatch, provider
):
    monkeypatch.setattr(engine, "STT_MIN_LIFE_S", 0.2)
    session = real_stt_session(provider)
    heard: list[str] = []
    session.events.subscribe(EventType.USER_TRANSCRIPT_FINAL, lambda e: heard.append(e.data["text"]))
    await session.start()
    try:
        await feed(session, quiet(100))
        assert await wait_for(lambda: heard == ["hello number 1"])
        # The line goes quiet (a hold), and the provider gives up on it.
        assert await wait_for(lambda: session._stt_stream is None)
        await asyncio.sleep(0.6)
        assert len(stt_server.connections) == 1, "reconnected with nothing to say"

        await feed(session, speech(200))
        assert await wait_for(lambda: heard == ["hello number 1", "hello number 2"])
        assert await wait_for(lambda: session._stt_stream is not None)
        assert session.state is not SessionState.ENDED
    finally:
        await session.aclose()


async def test_a_provider_that_keeps_hanging_up_is_given_up_on(stt_server):
    stt_server.idle_s = 5
    stt_server.reject = {"deepgram"}
    session = real_stt_session("deepgram", "sarvam")
    await session.start()
    try:
        for _ in range(100):
            await feed(session, quiet(20))
            await asyncio.sleep(0.02)
        assert [name for name, _ in stt_server.connections] == ["deepgram", "sarvam"]
        assert session.stt_chain.active_provider == "sarvam"
        # Nothing said meanwhile was lost: Sarvam got all that Deepgram did not.
        assert len(stt_server.connections[1][1]) > 50
    finally:
        await session.aclose()


async def test_reconnecting_to_a_dead_provider_backs_off(stt_server):
    stt_server.reject = {"deepgram"}
    session = real_stt_session("deepgram")
    await session.start()
    try:
        for _ in range(150):  # 3 s
            await feed(session, quiet(20))
            await asyncio.sleep(0.02)
        assert 2 <= len(stt_server.connections) <= 4
    finally:
        await session.aclose()


async def test_hanging_up_while_the_backlog_is_sent_closes_the_socket(monkeypatch):
    closed, sending = [], asyncio.Event()

    async def stuck(_self, _data):
        sending.set()
        await asyncio.Event().wait()

    async def stop(self):
        closed.append(self)

    monkeypatch.setattr(FakeSTTStream, "push_audio", stuck)
    monkeypatch.setattr(FakeSTTStream, "stop_stream", stop)
    session = VoiceSession(
        "x", build_config(), DictCredentialResolver(dict.fromkeys(KEYS, "k")), await_answer=True
    )
    await session.start()
    session.mark_answered()
    await feed(session, quiet(100))
    await asyncio.wait_for(sending.wait(), timeout=2)
    await session.aclose()
    assert len(closed) == 1


@pytest.mark.parametrize("connect_s", [0.0, 0.5, 3.0])
def test_words_spoken_at_the_answer_survive_the_connection_delay(connect_s):
    result = run_virtual(
        sim(
            [Say("Hello, who is this please?", wait=False), Silence(6), HangUp()],
            latency=Latency(stt_connect_s=connect_s),
            ring_s=25,
        ).run
    )
    assert result.lines("user") == ["Hello, who is this please?"]
    # The greeting does not wait for the socket: 25 s of ringing, then TTS.
    first = result.of_type(EventType.LATENCY_SAMPLE)[0]
    assert first.data["stage"] == "response" and first.data["ms"] < 200


def test_an_outage_at_the_answer_ends_the_call_as_failed():
    call = sim([Silence(60)], ring_s=25)
    call.line.down.add("sim_stt")
    call.line.down.add("sim_stt_backup")
    result = run_virtual(call.run)
    assert (result.ended_by, result.payload["status"]) == ("agent", "failed")
    assert result.duration_s < 30


# --------------------------------------------------------------------------- #
#  The monitor loop
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("after", ["silence", "max_duration"])
def test_speaking_over_a_silence_prompt_does_not_stop_the_monitor(after):
    """The caller's turn cancels the prompt, which used to cancel the monitor."""
    spoke = []

    def on_session(session, line):
        def talk_over(event):
            if event.data["action"] == "prompt" and (after == "max_duration" or not spoke):
                spoke.append(asyncio.ensure_future(session._on_turn_committed("Yes?", "test", None)))

        session.events.subscribe(EventType.SILENCE_TIMEOUT, talk_over)

    config = sim_agent_config(max_call_duration_s=120)
    result = run_virtual(
        sim([Silence(900)], config=config, on_session=on_session).run, limit_s=1_000
    )
    assert spoke and result.ended_by == "agent"
    (ended,) = result.of_type(EventType.CALL_ENDED_BY_AGENT)
    if after == "silence":
        assert prompts(result) == ["prompt", "prompt", "prompt", "hangup"] and result.duration_s < 60
    else:
        assert ended.data["reason"] == "max_duration" and result.duration_s < 130


def test_a_failing_tick_does_not_stop_the_monitor():
    def on_session(session, line):
        say, calls = session.say, []

        async def say_once_broken(text, **kwargs):
            calls.append(text)
            if len(calls) == 2:
                raise RuntimeError("boom")
            await say(text, **kwargs)

        session.say = say_once_broken

    result = run_virtual(sim([Silence(900)], on_session=on_session).run, limit_s=1_000)
    assert prompts(result) == ["prompt", "prompt", "hangup"]


# --------------------------------------------------------------------------- #
#  Backchannels
# --------------------------------------------------------------------------- #


LONG = "We are open from nine in the morning until six in the evening on every single weekday this month."


@pytest.mark.parametrize("word", ["theek hai", "uh-huh", "ஆமாம்", "haan haan haan", "accha theek hai"])
def test_the_agent_talks_on_through_a_listening_noise(word):
    result = run_virtual(
        sim(["When are you open?", Interrupt(word, after_s=1.0), Silence(8), HangUp()],
            brain=ScriptedAgent([LONG])).run
    )
    assert result.agent_said("this month") and not result.of_type(EventType.USER_INTERRUPTED_AGENT)
    assert result.lines("user") == ["When are you open?"]


@pytest.mark.parametrize("words", ["theek nahi hai, ruko", "haan lekin suno"])
def test_an_objection_that_starts_like_agreement_interrupts(words):
    result = run_virtual(
        sim(["When are you open?", Interrupt(words, after_s=1.0), Silence(3), HangUp()],
            brain=ScriptedAgent([LONG])).run
    )
    assert result.of_type(EventType.USER_INTERRUPTED_AGENT) and result.lines("user")[-1] == words


QUESTION = "Would you like me to book the appointment for this coming Thursday at four in the afternoon?"


def answers(reply: str, *steps) -> list[str]:
    result = run_virtual(
        sim(["Tell me.", *steps, HangUp()], brain=ScriptedAgent([reply, "Booked."])).run
    )
    return result.lines("user")[1:]


def test_an_early_yes_to_a_question_is_not_its_answer():
    """Half the question was still to come: the silence prompt asks again."""
    assert answers(QUESTION, Interrupt("haan", after_s=1.5), Silence(9)) == []


def test_a_yes_near_the_end_of_a_question_is_its_answer():
    assert answers(QUESTION, Interrupt("haan", after_s=5.4), Silence(4)) == ["haan"]


def test_a_yes_near_the_end_is_not_an_answer_when_something_else_follows():
    steps = Interrupt("haan", after_s=5.4), Say("Thursday ko nahi.", after_s=0.0)
    assert answers(QUESTION, *steps)[-1] == "Thursday ko nahi."


ONE = ["Shall I send five thousand rupees to Ravi Kumar from your savings account?"]
SEVERAL = ["Your balance is nine thousand rupees.", *ONE]
#: Synthesised in one piece, so where the question starts is an estimate.
JOINED = [" ".join(SEVERAL)]
SHORT = ["Theek hai?"]
SHORT_LAST = ["Your balance is nine thousand rupees.", *SHORT]


def pcm_bytes(session: VoiceSession, ms: float) -> int:
    return int(session.output_format.bytes_per_second * ms / 1000) // 2 * 2


async def haan_at(segments: list[str], heard_ms: float, *, timed: bool = True) -> bool:
    """Is a "haan" the agent's answer, if the caller says it ``heard_ms`` into the
    closing question *as they hear it*, a transport queue later than we sent it?

    60 ms of audio per character. Negative: that long before the end.
    """
    config = build_config(first_message="", wait_for_greeting=True)
    session = VoiceSession("q", config, DictCredentialResolver(dict.fromkeys(KEYS, "k")))
    await session.start()
    committed: list[str] = []

    async def commit(text, *_args):
        committed.append(text)

    session._on_turn_committed = commit
    try:
        session._begin_utterance()
        session._segments = [
            {"text": text, "audio_ms": len(text) * 60.0 if timed else 0.0} for text in segments
        ]
        total = sum(len(text) for text in segments) * 60
        question = len(ONE[0] if segments[-1] in (*ONE, *JOINED) else segments[-1]) * 60
        start = total - (question if heard_ms >= 0 else 0)
        sent_ms = start + heard_ms + engine.TRANSPORT_QUEUE_S * 1000
        session._pushed_audio_ms = total
        session.playback.push(bytes(pcm_bytes(session, total)))
        session.state = SessionState.LISTENING

        def play(ms: float) -> None:
            session.playback.read_nowait(pcm_bytes(session, ms))

        play(min(sent_ms, total))
        if sent_ms > total:
            session.playback.drained_at = time.monotonic() - (sent_ms - total) / 1000
        # The detector needs a few frames; they play on while it does.
        audio = speech(520)[6 * 640 :]  # the recording starts with 120 ms of silence
        for at in range(0, len(audio), 640):
            await session.push_audio(audio[at : at + 640])
            await asyncio.sleep(0.02)
            play(20)
        fakes.FakeSTT.last_stream.inject("haan")
        await asyncio.sleep(0)
        for _ in range(60):
            await session.push_audio(quiet(20))
            await asyncio.sleep(0.02)
            play(20)
        play(total)
        session.playback.drained_at -= 1
        for _ in range(5):
            await session.push_audio(quiet(20))
        return committed == ["haan"]
    finally:
        await session.aclose()


@pytest.mark.parametrize("onset_ms", [20, 200, 800])
@pytest.mark.parametrize("segments", [ONE, SEVERAL, JOINED], ids=["one", "several", "joined"])
async def test_a_yes_before_the_question_was_heard_is_not_an_answer(segments, onset_ms):
    assert not await haan_at(segments, onset_ms)


@pytest.mark.parametrize("segments", [SHORT, SHORT_LAST], ids=["alone", "after a statement"])
async def test_a_yes_to_a_very_short_question(segments):
    """600 ms long: 20 and 200 ms in, the caller cannot know what is asked."""
    assert not await haan_at(segments, 20)
    assert not await haan_at(segments, 200)
    assert await haan_at(segments, 800)


@pytest.mark.parametrize("segments", [ONE, SEVERAL, JOINED, SHORT, SHORT_LAST])
@pytest.mark.parametrize("before_end_ms", [-200, 0])
async def test_a_yes_as_the_question_ends_is_an_answer(segments, before_end_ms):
    if before_end_ms:
        assert await haan_at(segments, before_end_ms)
    else:
        assert await haan_at(segments, len(ONE[0] if len(segments[-1]) > 20 else segments[-1]) * 60)


async def test_a_yes_to_a_question_of_unknown_timing_is_not_an_answer():
    assert not await haan_at(ONE, -200, timed=False)


@pytest.mark.parametrize("word", ["bilkul", "बिल्कुल"])
def test_bilkul_is_treated_like_haan(word):
    assert answers(LONG, Interrupt(word, after_s=1.5), Silence(8)) == []
    assert answers(QUESTION, Say(word)) == [word]


def test_a_yes_to_the_statement_before_the_question_is_not_an_answer():
    assert answers(f"{LONG} {QUESTION}", Interrupt("haan", after_s=1.5), Silence(15)) == []


def test_a_yes_to_a_statement_is_not_an_answer():
    assert answers(LONG, Interrupt("haan", after_s=1.5), Silence(8)) == []


# --------------------------------------------------------------------------- #
#  PIN capture
# --------------------------------------------------------------------------- #


def capture(session, _line):
    session.set_pin_capture(True)


def test_pin_entry_is_not_interrupted_by_silence_prompts_and_keeps_the_socket():
    """Longer than the caller-silence window, and than the socket's idle limit."""
    result = run_virtual(
        sim([Do(capture), Silence(20), Press("48"), Silence(20), Press("2910#"),
             Do(lambda session, _: session.set_pin_capture(False)),
             Say("What is on my calendar?", wait=False), Silence(3), HangUp()]).run
    )
    assert prompts(result) == [] and not result.of_type(EventType.PIN_CAPTURE_EXPIRED)
    assert not result.of_type(EventType.PROVIDER_STREAM_BROKEN)
    assert result.lines("user") == ["What is on my calendar?"]


def test_pin_capture_that_nobody_ends_expires():
    result = run_virtual(
        sim([Do(capture), Silence(30), Press("4"), Silence(50),
             Say("Can you hear me?", wait=False), Silence(3), HangUp()]).run
    )
    (expired,) = result.of_type(EventType.PIN_CAPTURE_EXPIRED)
    pressed_at = 30  # the limit runs from the last key, not from the start
    since_start = expired.timestamp - result.events[0].timestamp
    assert since_start == pytest.approx(pressed_at + engine.PIN_CAPTURE_LIMIT_S, abs=2)
    assert result.lines("user") == ["Can you hear me?"]


def test_key_presses_reset_the_idle_clock():
    steps = [Press("1"), Silence(8), Press("2"), Silence(8), Press("3"), Silence(8), HangUp(abrupt=True)]
    result = run_virtual(sim(steps).run)
    assert prompts(result) == [] and result.duration_s > 24
