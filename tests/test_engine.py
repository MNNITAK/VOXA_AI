"""End-to-end engine tests.

These drive a real :class:`VoiceSession` against in-memory providers and assert
on the behaviours that are hard to eyeball on a live call: that failover
actually switches provider mid-call, that barge-in truncates conversation
history to what the caller heard, and that a stale generation cannot leak audio
into the next turn.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from core.config.schemas import AgentConfig, ProviderChain, ProviderLink
from core.engine.events import EventType
from core.engine.session import SessionState, VoiceSession
from core.providers.chain import BREAKERS
from core.providers.registry import DictCredentialResolver
from tests import fakes
from tests.fakes import quiet, speech, tone

CREDENTIALS = DictCredentialResolver(
    {
        "fake_stt": "k", "backup_stt": "k",
        "fake_tts": "k", "backup_tts": "k",
        "fake_llm": "k", "backup_llm": "k",
    }
)


def build_config(**overrides) -> AgentConfig:
    config = AgentConfig(
        name="Test Agent",
        system_prompt="You are a test agent.",
        first_message="Hello, this is a test.",
        stt=ProviderChain(
            links=[
                ProviderLink(provider="fake_stt", timeout_ms=2_000),
                ProviderLink(provider="backup_stt", timeout_ms=2_000),
            ]
        ),
        tts=ProviderChain(
            links=[
                ProviderLink(provider="fake_tts", timeout_ms=2_000),
                ProviderLink(provider="backup_tts", timeout_ms=2_000),
            ]
        ),
        llm=ProviderChain(
            links=[
                ProviderLink(provider="fake_llm", timeout_ms=2_000),
                ProviderLink(provider="backup_llm", timeout_ms=2_000),
            ]
        ),
    )
    for key, value in overrides.items():
        setattr(config, key, value)
    return config


@pytest.fixture(autouse=True)
def _clean_state():
    fakes.reset_fakes()
    BREAKERS.reset()
    yield
    fakes.reset_fakes()
    BREAKERS.reset()


#: Trailing quiet long enough to close a turn.
#:
#: Endpointing now applies a silence floor even when the STT provider reports
#: end-of-utterance, so a turn needs real silence after it rather than just a
#: provider endpoint. These tests used to feed 120-200ms because the endpoint
#: committed instantly; that bypass is the defect fixed in
#: tests/test_turn_endpointing.py, and this is what the contract costs.
CLOSING_QUIET_MS = 400

#: Same, for an utterance with no terminal punctuation - it gets the longer
#: incomplete-sentence window before the provider is believed.
CLOSING_QUIET_INCOMPLETE_MS = 1_300


async def feed(session: VoiceSession, audio: bytes, *, chunk_ms: float = 20.0) -> None:
    """Push audio in realistic frame-sized pieces."""
    frame = int(session.input_format.bytes_per_second * chunk_ms / 1000)
    for offset in range(0, len(audio), frame):
        await session.push_audio(audio[offset : offset + frame])
        await asyncio.sleep(0)


async def settle(seconds: float = 0.3) -> None:
    await asyncio.sleep(seconds)


def start_transport(session: VoiceSession) -> asyncio.Task[None]:
    """Simulate the media transport draining playback in real time.

    Several behaviours depend on audio actually being consumed - notably
    ``played_ms``, which is how the engine knows where a barge-in cut the agent
    off. Without a consumer the buffer just accumulates and those paths never
    exercise.
    """
    frame = int(session.output_format.bytes_per_second * 0.02)

    async def pump() -> None:
        try:
            while True:
                session.read_audio_nowait(frame)
                await asyncio.sleep(0.02)
        except asyncio.CancelledError:
            raise

    return asyncio.create_task(pump(), name="fake-transport")


# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_greeting_is_spoken_on_start():
    session = VoiceSession("call-1", build_config(), CREDENTIALS)
    await session.start()
    await settle()

    assert "Hello, this is a test." in fakes.FakeTTS.spoken
    assert session.playback.pending_bytes > 0, "greeting audio should be queued"
    await session.aclose()


@pytest.mark.asyncio
async def test_full_turn_produces_a_response():
    session = VoiceSession("call-2", build_config(), CREDENTIALS)
    await session.start()
    await settle()
    session.playback.clear()

    stream = fakes.FakeSTT.last_stream
    assert stream is not None
    stream.inject("I'd like to book an appointment.")
    await feed(session, quiet(CLOSING_QUIET_MS))
    await settle(0.5)

    said = " ".join(fakes.FakeTTS.spoken)
    assert "help with that" in said
    entries = [e.text for e in session.context.transcript]
    assert "I'd like to book an appointment." in entries
    assert session.metrics.turns, "a turn should have been recorded"
    await session.aclose()


@pytest.mark.asyncio
async def test_llm_failover_switches_provider_mid_call():
    session = VoiceSession("call-3", build_config(), CREDENTIALS)
    failovers: list[dict] = []
    session.events.subscribe(EventType.PROVIDER_FAILOVER, lambda e: failovers.append(e.data))

    await session.start()
    await settle()

    fakes.FakeLLM.fail = True  # primary goes down mid-call
    stream = fakes.FakeSTT.last_stream
    assert stream is not None
    stream.inject("Are you still there?")
    await feed(session, quiet(CLOSING_QUIET_MS))
    await settle(0.6)

    assert failovers, "expected a failover event"
    assert failovers[0]["to_provider"] == "backup_llm"
    assert "backup model" in " ".join(fakes.FakeTTS.spoken)
    assert session.llm_chain.active_provider == "backup_llm"
    await session.aclose()


@pytest.mark.asyncio
async def test_circuit_breaker_opens_and_skips_dead_provider():
    fakes.FakeLLM.fail = True
    session = VoiceSession("call-4", build_config(), CREDENTIALS)
    await session.start()
    await settle()

    stream = fakes.FakeSTT.last_stream
    assert stream is not None
    for i in range(4):
        stream.inject(f"message {i}")
        await feed(session, quiet(CLOSING_QUIET_MS))
        await settle(0.3)

    breaker = next(b for k, b in BREAKERS.all().items() if "fake_llm" in k)
    assert breaker.consecutive_failures >= 1
    assert breaker.total_failures >= 1
    # The chain kept serving from the backup throughout.
    assert session.llm_chain.active_provider == "backup_llm"
    await session.aclose()


@pytest.mark.asyncio
async def test_barge_in_truncates_history_to_what_was_heard():
    fakes.FakeLLM.replies = [
        "This is a fairly long reply that the caller will interrupt partway through it."
    ]
    fakes.FakeTTS.chunk_delay_s = 0.02  # stretch playback so we can interrupt

    config = build_config()
    config.barge_in.min_speech_ms = 60
    # The in-memory transport loops nothing back, so there is no echo to guard
    # against - the same situation as a WebRTC leg with acoustic echo
    # cancellation. On a PSTN leg the default 700 ms guard is what stops the
    # agent's own voice truncating its greeting.
    config.barge_in.echo_guard_ms = 0
    config.barge_in.require_transcript = False
    session = VoiceSession("call-5", config, CREDENTIALS)

    interrupts: list[dict] = []
    session.events.subscribe(
        EventType.USER_INTERRUPTED_AGENT, lambda e: interrupts.append(e.data)
    )

    await session.start()
    transport = start_transport(session)
    await settle(0.4)

    stream = fakes.FakeSTT.last_stream
    assert stream is not None
    stream.inject("Tell me about your services.")
    await feed(session, quiet(CLOSING_QUIET_MS))
    await settle(0.3)

    assert session.state is SessionState.SPEAKING, "agent should be mid-utterance"

    # Caller talks over the agent. Real speech, not a tone: the engine runs a
    # neural VAD now, and a 300 Hz sine correctly is not a person talking.
    await feed(session, speech(400))
    await settle(0.2)

    assert interrupts, "barge-in should have fired"
    assert session.state is SessionState.LISTENING
    assert 0.0 < interrupts[0]["played_ms"]

    truncated = [e for e in session.context.transcript if e.interrupted]
    assert truncated, "an interrupted agent turn should be recorded"
    # The metrics must agree with the transcript. They previously did not:
    # end_turn() ran during cancellation, so current_turn was already None by
    # the time the flag was set and the summary always reported zero.
    assert session.metrics.summary()["interruptions"] >= 1
    assert len(truncated[0].text) < len(fakes.FakeLLM.replies[0]), (
        "history must record only what the caller actually heard"
    )

    transport.cancel()
    await session.aclose()


@pytest.mark.asyncio
async def test_back_to_back_utterances_both_deliver_audio():
    """Greeting and reply must each reach the caller in full.

    Regression test for a live-call failure where the agent went completely
    silent. The synthesis queue lived on the session and the playback writer
    re-read it every iteration, so starting a second utterance swapped the queue
    underneath the still-running first writer. Two writers then raced on one
    queue: items were pulled by the wrong writer, failed its generation check,
    and were dropped. The queue is now owned by its writer.

    Slow synthesis widens the overlap window that made the race observable.
    """
    fakes.FakeTTS.chunk_delay_s = 0.05
    fakes.FakeLLM.replies = ["Of course. What date were you thinking of?"]

    session = VoiceSession("call-queue-ownership", build_config(), CREDENTIALS)
    await session.start()
    transport = start_transport(session)
    await settle(0.5)

    greeting_audio = session.playback.played_ms
    assert greeting_audio > 0, "greeting produced no audio"

    stream = fakes.FakeSTT.last_stream
    assert stream is not None
    stream.inject("I'd like to book a table.")
    await feed(session, quiet(CLOSING_QUIET_MS))
    # The reply is two sentences at 50 ms/slice, and the turn is not complete
    # until every one has been written to playback.
    await settle(2.5)

    spoken = " ".join(fakes.FakeTTS.spoken)
    assert "Hello, this is a test." in spoken
    assert "What date" in spoken, "the reply was never synthesised"

    agent_lines = [e for e in session.context.transcript if e.speaker == "agent"]
    assert len(agent_lines) >= 2, "the reply never reached the transcript"

    transport.cancel()
    await session.aclose()


@pytest.mark.asyncio
async def test_no_barge_in_before_any_audio_reaches_the_caller():
    """A reply must not be cancellable before the caller has heard any of it.

    Regression test for a deadlock seen on a live call. The session state flips
    to SPEAKING when synthesis *begins*, which with a slow (non-streaming) TTS
    provider is a second or more before audio plays. The caller, hearing
    silence, says "hello?" - that cancelled the reply at played_ms=0, so they
    heard nothing, so they spoke again, cancelling the next reply. Three
    consecutive responses were destroyed this way and the agent went mute for
    the rest of the call.
    """
    fakes.FakeTTS.chunk_delay_s = 0.12  # slow synthesis, like a non-streaming provider
    fakes.FakeLLM.replies = ["Let me help you with that booking right away."]

    config = build_config()
    config.barge_in.min_speech_ms = 60
    session = VoiceSession("call-bargein-guard", config, CREDENTIALS)

    interrupts: list[dict] = []
    session.events.subscribe(
        EventType.USER_INTERRUPTED_AGENT, lambda e: interrupts.append(e.data)
    )

    await session.start()
    # Deliberately NO transport - nothing drains playback, so played_ms stays 0.
    await settle(0.3)

    stream = fakes.FakeSTT.last_stream
    assert stream is not None
    stream.inject("I'd like to book a table.")
    await feed(session, quiet(CLOSING_QUIET_MS))
    await settle(0.15)

    # Caller talks while the agent is mid-synthesis but before audio played.
    await feed(session, speech(400))
    await settle(0.2)

    assert not interrupts, (
        "barge-in fired before any audio reached the caller — this is the "
        "deadlock that muted a live call"
    )
    await session.aclose()


@pytest.mark.asyncio
async def test_superseded_generation_does_not_leak_audio():
    """A cancelled turn must not push audio after a newer turn started."""
    fakes.FakeTTS.chunk_delay_s = 0.05
    fakes.FakeLLM.replies = ["First reply that gets cancelled.", "Second reply."]

    session = VoiceSession("call-6", build_config(), CREDENTIALS)
    # This exercises generation guarding, not turn cadence. The commit cooldown
    # would otherwise (correctly) refuse to treat two utterances 80 ms apart as
    # separate turns, so it is disabled to keep the two concerns independent.
    session.turn_detector.COMMIT_COOLDOWN_MS = 0.0
    await session.start()
    await settle(0.3)

    stream = fakes.FakeSTT.last_stream
    assert stream is not None

    stream.inject("First question.")
    await feed(session, quiet(CLOSING_QUIET_MS))
    await asyncio.sleep(0.08)

    generation_before = session._generation
    stream.inject("Second question.")  # supersedes the first mid-flight
    # Enough silence to close the second turn. `feed` pushes audio faster than
    # real time, so the first reply is still being synthesised when this lands -
    # which is the collision this test is about.
    await feed(session, quiet(CLOSING_QUIET_MS))
    await settle(0.6)

    assert session._generation > generation_before
    # Exactly one response task survives; no orphaned writer remains.
    assert session._response_task is None or session._response_task.done()
    await session.aclose()


@pytest.mark.asyncio
async def test_tool_call_round_trip():
    from core.config.schemas import ToolConfig
    from core.providers.base import ToolCall

    config = build_config()
    config.tools = [
        ToolConfig(
            name="get_current_time",
            description="Get the time.",
            kind="builtin",
            filler_phrase="One moment.",
        )
    ]
    fakes.FakeLLM.next_tool_calls = [ToolCall(id="t1", name="get_current_time", arguments={})]
    fakes.FakeLLM.replies = ["It is currently the afternoon."]

    session = VoiceSession("call-7", config, CREDENTIALS)
    tool_events: list[str] = []
    session.events.subscribe(
        EventType.TOOL_CALL_COMPLETED, lambda e: tool_events.append(e.data["tool"])
    )

    await session.start()
    await settle(0.3)

    stream = fakes.FakeSTT.last_stream
    assert stream is not None
    stream.inject("What time is it?")
    await feed(session, quiet(CLOSING_QUIET_MS))
    await settle(0.7)

    assert "get_current_time" in tool_events
    assert "One moment." in fakes.FakeTTS.spoken, "filler should cover the tool latency"
    assert any(e.tool_name == "get_current_time" for e in session.context.transcript)
    await session.aclose()


@pytest.mark.asyncio
async def test_metrics_capture_latency_and_cost():
    session = VoiceSession("call-8", build_config(), CREDENTIALS)
    await session.start()
    await settle(0.3)

    stream = fakes.FakeSTT.last_stream
    assert stream is not None
    stream.inject("Hello there.")
    await feed(session, quiet(150))
    await settle(0.5)

    await session.aclose()
    summary = session.metrics.summary()

    assert summary["turns"] >= 1
    assert summary["latency"]["avg_response_ms"] > 0
    assert summary["cost"]["total"] > 0
    assert summary["cost"]["tts"] > 0


@pytest.mark.asyncio
async def test_language_switch_is_detected_and_reported():
    session = VoiceSession("call-9", build_config(), CREDENTIALS)
    switches: list[dict] = []
    session.events.subscribe(EventType.LANGUAGE_DETECTED, lambda e: switches.append(e.data))

    await session.start()
    await settle(0.3)

    stream = fakes.FakeSTT.last_stream
    assert stream is not None
    stream.inject("你好，我想预约。", language="zh-CN")
    await feed(session, quiet(150))
    await settle(0.4)

    assert switches and switches[0]["language"] == "zh-CN"
    assert session.context.active_language == "zh-CN"
    await session.aclose()


@pytest.mark.asyncio
async def test_session_survives_stt_outage_at_start():
    """No STT at all is fatal, and must fail cleanly rather than hang."""
    fakes.FakeSTT.fail = True
    fakes.BackupSTT.fail = True

    session = VoiceSession("call-10", build_config(), CREDENTIALS)
    errors: list[dict] = []
    session.events.subscribe(EventType.SESSION_ERROR, lambda e: errors.append(e.data))

    await session.start()

    assert errors and errors[0].get("fatal") is True
    assert session.state is SessionState.ENDED


@pytest.mark.asyncio
async def test_stt_failover_when_primary_is_down():
    fakes.FakeSTT.fail = True  # backup should take over

    session = VoiceSession("call-11", build_config(), CREDENTIALS)
    await session.start()
    await settle(0.3)

    assert session.state is not SessionState.ENDED
    assert fakes.BackupSTT.last_stream is not None
    assert session.stt_chain.active_provider == "backup_stt"
    await session.aclose()


async def test_interrupting_the_greeting_does_not_end_the_call():
    """A barge-in during the greeting must not tear the call down.

    `start()` awaits the greeting task, and barge-in cancels it. That
    CancelledError used to propagate out of `start()`; because it is a
    BaseException the worker's `except Exception` never saw it, so the call was
    filed as `completed` after ~3 seconds with no error while the caller sat on
    a dead line. On a PSTN leg the agent's own echo triggered it every call.
    """
    fakes.FakeLLM.replies = ["Of course, I can help with that."]
    fakes.FakeTTS.chunk_delay_s = 0.02

    config = build_config()
    config.first_message = "Good day, Smile Dental Care, how can I help you?"
    config.wait_for_greeting = False
    config.barge_in.min_speech_ms = 60
    config.barge_in.echo_guard_ms = 0  # in-memory transport has no echo
    config.barge_in.require_transcript = False
    session = VoiceSession("call-greet-interrupt", config, CREDENTIALS)

    start = asyncio.create_task(session.start())
    transport = start_transport(session)
    await settle(0.15)

    # Cut in while the greeting is still playing.
    await feed(session, speech(400))
    await settle(0.25)

    # start() must return normally rather than raising CancelledError.
    await asyncio.wait_for(start, timeout=3.0)
    assert not start.cancelled()

    assert session.state is not SessionState.ENDED, "the call must still be live"

    # And the session must still work afterwards. Enough trailing silence to
    # clear the VAD hangover left by the tone burst - the turn detector only
    # evaluates on incoming frames, so wall-clock waiting alone commits nothing.
    # The hangover is 800 ms at the default sensitivity, and the endpoint floor
    # runs only after it, so this must comfortably exceed the two together.
    stream = fakes.FakeSTT.last_stream
    assert stream is not None
    stream.inject("I need an appointment.")
    await feed(session, quiet(1_400))
    await settle(0.5)

    # Assert on what was actually synthesised rather than on the transcript:
    # the transcript entry only settles once playback finishes, so checking it
    # here would be timing-dependent for no extra coverage.
    assert any("help with that" in said for said in fakes.FakeTTS.spoken[1:]), (
        f"the agent should still answer after its greeting was interrupted; "
        f"spoke {fakes.FakeTTS.spoken}"
    )
    transport.cancel()
    await session.aclose()


@pytest.mark.asyncio
async def test_greeting_waits_for_the_media_path():
    """The agent must not speak into an RTP path that is not up yet.

    On a SIP leg the carrier is still completing the INVITE when the agent
    joins. Audio sent into that window is discarded, and on live inbound calls
    the whole greeting vanished - the caller answered to silence and the first
    thing they heard was the "Are you still there?" prompt seconds later.
    """
    session = VoiceSession("call-media", build_config(), CREDENTIALS)
    start = asyncio.create_task(session.start())

    # No inbound audio yet, so nothing should have been synthesised.
    await settle(0.4)
    assert not fakes.FakeTTS.spoken, "greeting was spoken before media was up"

    # Caller audio arriving proves the path is established.
    await feed(session, quiet(60))
    await settle(0.5)

    assert "Hello, this is a test." in fakes.FakeTTS.spoken
    await asyncio.wait_for(start, timeout=5.0)
    await session.aclose()


@pytest.mark.asyncio
async def test_greeting_still_happens_on_a_silent_line():
    """A caller who never makes a sound must still be greeted."""
    import core.engine.session as session_module

    original = session_module.MEDIA_READY_TIMEOUT_S
    session_module.MEDIA_READY_TIMEOUT_S = 0.3
    try:
        session = VoiceSession("call-silent", build_config(), CREDENTIALS)
        await session.start()
        await settle(0.4)
        assert "Hello, this is a test." in fakes.FakeTTS.spoken
        await session.aclose()
    finally:
        session_module.MEDIA_READY_TIMEOUT_S = original


@pytest.mark.asyncio
async def test_provider_endpoint_storm_does_not_produce_a_turn_per_fragment():
    """Deepgram splits one utterance into several finals, each with an endpoint.

    Committing every one fired an LLM response per fragment, and each cancelled
    the previous mid-playback: a live call went "What's on" -> "dental" ->
    "dental supports" in 1.7 s, so the caller heard fragments and the answer to
    what they actually said arrived a turn late.
    """
    session = VoiceSession("call-storm", build_config(), CREDENTIALS)
    await session.start()
    await feed(session, quiet(60))
    await settle(0.4)

    turns: list[dict] = []
    session.events.subscribe(EventType.TURN_COMPLETED, lambda e: turns.append(e.data))

    stream = fakes.FakeSTT.last_stream
    assert stream is not None

    # Three finals in rapid succession, exactly as the provider segments a
    # continuous sentence.
    for fragment in ("What's on", "dental", "dental supports"):
        stream.inject(fragment)
        await feed(session, quiet(80))
        await asyncio.sleep(0.05)

    # None of those short gaps may close a turn. Only now, once the caller has
    # genuinely stopped, should the assembled utterance commit - exactly once.
    await feed(session, quiet(CLOSING_QUIET_INCOMPLETE_MS))
    await settle(0.4)

    assert len(turns) == 1, f"expected one turn for one utterance, got {[t['text'] for t in turns]}"
    await session.aclose()
