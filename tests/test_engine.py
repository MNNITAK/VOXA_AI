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
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from core.config.schemas import AgentConfig, ProviderChain, ProviderLink
from core.engine.events import EventType
from core.engine.session import SessionState, VoiceSession
from core.providers.base import Transcript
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


async def wait_for(predicate, *, timeout: float = 6.0, interval: float = 0.02) -> bool:
    """Wait for a condition instead of guessing at a sleep.

    Fixed sleeps in these tests are the difference between a suite that passes
    on an idle laptop and one that fails in CI: a stalled-LLM scenario needs
    the stall to expire *and* the next reply to land, and neither has a
    predictable duration under load.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(interval)
    return predicate()


async def wait_until_audible(
    session: VoiceSession, *, ms: float = 500.0, timeout: float = 4.0
) -> None:
    """Wait until the caller has actually heard ``ms`` of the agent.

    ``BargeInGate.MIN_AUDIBLE_MS`` refuses to interrupt a reply the caller
    cannot have heard yet, so a test that interrupts the instant the state
    flips to SPEAKING is asserting on a barge-in that will never fire. Waiting
    on ``played_ms`` rather than on a sleep keeps it off the wall clock, so a
    slow machine does not make it flaky.
    """
    deadline = time.monotonic() + timeout
    while session.playback.played_ms < ms and time.monotonic() < deadline:
        await asyncio.sleep(0.02)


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

    # Caller talks over the agent, once there is something to talk over. Real
    # speech, not a tone: the engine runs a neural VAD now, and a 300 Hz sine
    # correctly is not a person talking.
    await wait_until_audible(session)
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
async def test_language_without_a_voice_is_answered_in_hindi():
    """Assamese is understood, but there is no Assamese voice: reply in Hindi.

    Both halves matter. The model has to be told to answer in Hindi, or it
    writes Assamese that a Hindi voice then mispronounces; and TTS has to be
    asked for Hindi, or Sarvam rejects the request outright.
    """
    session = VoiceSession("call-as", build_config(), CREDENTIALS)
    await session.start()
    await settle(0.3)
    greeting_count = len(fakes.FakeTTS.spoken)

    stream = fakes.FakeSTT.last_stream
    assert stream is not None
    stream.inject("মই এটা এপইণ্টমেণ্ট বুক কৰিব বিচাৰো।", language="as-IN")
    await feed(session, quiet(CLOSING_QUIET_MS))
    await settle(0.6)

    assert session.context.active_language == "as-IN"

    system = " ".join(m.content for m in fakes.FakeLLM.last_messages if m.role == "system")
    assert "Assamese" in system and "reply in Hindi" in system

    replies = fakes.FakeTTS.spoken_languages[greeting_count:]
    assert replies, "the agent should have answered"
    assert set(replies) == {"hi-IN"}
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


@pytest.mark.asyncio
async def test_superseded_reply_does_not_bleed_into_the_next_turn():
    """A new turn that supersedes a reply must not leave that reply playing.

    Barge-in clears the playback buffer; superseding did not. So whenever the
    barge-in gate declined - echo guard, backchannel, or the reply not yet
    audible - but the turn committed anyway, the previous answer's audio stayed
    queued and played on top of the new question until the new reply's first
    sentence happened to reset playback. The caller asked something and heard
    the tail of the last answer, cut off mid-word.
    """
    fakes.FakeLLM.replies = [
        "We open at nine. Parking is free at the back. Ask for Ravi at reception.",
        "Yes, we are open on Saturday.",
    ]
    fakes.FakeTTS.chunk_delay_s = 0.02

    session = VoiceSession("call-supersede-audio", build_config(first_message=""), CREDENTIALS)
    pump = start_transport(session)
    try:
        await session._on_turn_committed("What time do you open?", "silence", "en-US")
        await settle(0.5)
        assert session.playback.pending_ms > 0, "first reply should still be playing"

        await session._on_turn_committed("Are you open on Saturday?", "silence", "en-US")

        assert session.playback.pending_ms == 0, (
            "audio answering the previous question is still queued against the new one"
        )
    finally:
        pump.cancel()
        await session.aclose()


@pytest.mark.asyncio
async def test_superseded_reply_is_recorded_before_the_next_question():
    """Cancelling a reply must not erase it from the history.

    ``_cancel_response`` kills the response task inside ``_generate_and_speak``,
    so the ``add_agent`` that normally runs at the end of ``_run_response``
    never happened. The model was handed two caller turns back to back with no
    answer between them, concluded the first was still unanswered, and answered
    it again - the agent sounding a question behind.
    """
    fakes.FakeLLM.replies = [
        "We open at nine. Parking is free at the back. Ask for Ravi at reception.",
        "Yes, we are open on Saturday.",
    ]
    fakes.FakeTTS.chunk_delay_s = 0.02

    session = VoiceSession("call-supersede-history", build_config(first_message=""), CREDENTIALS)
    pump = start_transport(session)
    try:
        await session._on_turn_committed("What time do you open?", "silence", "en-US")
        await settle(0.5)
        await session._on_turn_committed("Are you open on Saturday?", "silence", "en-US")
        await settle(1.5)

        roles = [m.role for m in session.context.messages_for_llm() if m.role != "system"]
        assert roles == ["user", "assistant", "user", "assistant"], roles

        cut = session.context.messages_for_llm()[2]
        assert cut.interrupted, "the superseded reply must be marked interrupted"
        assert "Ravi" not in cut.content, (
            "history claims the caller heard text that was never played"
        )
    finally:
        pump.cancel()
        await session.aclose()


@pytest.mark.asyncio
async def test_superseding_a_stalled_reply_does_not_re_record_the_previous_one():
    """Segments outlive the turn that produced them.

    A caller who gives up waiting on a slow model and repeats themselves
    supersedes a reply that is still in THINKING - it has produced no audio of
    its own, so ``_segments`` still describes the *previous*, already-recorded
    reply. Salvaging on "was a task in flight" writes that reply into history a
    second time, and the model then answers as though it had said it twice.
    """
    fakes.FakeLLM.replies = ["We open at nine.", "Let me check that.", "Yes, Saturday too."]

    session = VoiceSession("call-stalled", build_config(first_message=""), CREDENTIALS)
    pump = start_transport(session)
    try:
        await session._on_turn_committed("What time do you open?", "silence", "en-US")
        # Reply one has to be recorded *and* fully delivered before turn two
        # supersedes it. Waiting only for the message to exist leaves audio
        # still queued, so `_stop_speaking` truncates it to what was heard -
        # which is nothing yet - and the scenario under test never happens.
        await wait_for(
            lambda: session.state is SessionState.LISTENING
            and session.playback.pending_ms == 0
            and any(m.role == "assistant" for m in session.context.messages_for_llm())
        )

        fakes.FakeLLM.ttft_s = 3.0              # reply two stalls before any audio
        await session._on_turn_committed("And Saturday?", "silence", "en-US")
        assert await wait_for(lambda: session.state is SessionState.THINKING), (
            "reply two should be stalled in THINKING with no audio of its own"
        )

        await session._on_turn_committed("Hello? Saturday?", "silence", "en-US")
        fakes.FakeLLM.ttft_s = 0.0

        def assistant_turns() -> list[str]:
            return [
                m.content
                for m in session.context.messages_for_llm()
                if m.role == "assistant"
            ]

        # Reply three has to land before the count means anything.
        await wait_for(lambda: any("Saturday" in t for t in assistant_turns()))
        spoken = assistant_turns()
        # Once, whether in full or truncated. Reply one may legitimately be cut
        # short if turn two lands while it is still playing - what must never
        # happen is it appearing a second time, re-recorded from segments that
        # outlived it.
        assert sum("We open" in text for text in spoken) == 1, spoken
    finally:
        fakes.FakeLLM.ttft_s = 0.0
        pump.cancel()
        await session.aclose()


@pytest.mark.asyncio
async def test_agent_echo_never_becomes_a_caller_turn():
    """A phone line has no echo cancellation, so the agent hears itself.

    This is the difference between a browser call, which works, and a PSTN
    call, which did not. Chrome cancels the agent's voice before it reaches the
    microphone stream. A carrier does not, so the agent's own audio comes back
    on the caller's track, Deepgram transcribes it, and it used to flow
    straight into the turn detector - `_on_transcript` fed everything through
    unconditionally. The turn committed and the model was asked to answer the
    agent's own previous sentence, which the caller hears as an answer to the
    question before the one they asked.

    `echo_guard_ms` and `require_transcript` did not cover this. They decide
    whether echo may *interrupt*; neither stopped it becoming a turn.
    """
    reply = "We open at nine in the morning and close at six in the evening."
    fakes.FakeLLM.replies = [reply, "Second reply."]
    fakes.FakeTTS.chunk_delay_s = 0.02

    session = VoiceSession("call-echo", build_config(first_message=""), CREDENTIALS)
    pump = start_transport(session)
    turns: list[str] = []
    session.events.subscribe(
        EventType.TURN_COMPLETED, lambda e: turns.append(e.data["text"])
    )
    try:
        await session._on_turn_committed("What time do you open?", "silence", "en-US")
        await wait_until_audible(session)

        # The carrier loops the agent's own words back as caller audio.
        session._on_transcript(
            Transcript(
                text="we open at nine in the morning and close at six",
                is_final=True,
                endpoint=True,
                provider="deepgram",
            )
        )
        await settle(0.2)

        assert not session.turn_detector.has_pending_text, (
            f"the agent's own words were accumulated as caller speech: "
            f"{session.turn_detector.current_text!r}"
        )
        assert "we open at nine" not in " ".join(turns).lower(), turns
    finally:
        pump.cancel()
        await session.aclose()


@pytest.mark.asyncio
async def test_the_caller_is_still_heard_while_the_agent_is_speaking():
    """Echo suppression must not deafen the agent to a real interruption.

    The guard keys on the words matching what the agent is saying, not on the
    agent being audible - otherwise every genuine barge-in would be swallowed
    along with the echo, which is a worse bug than the one being fixed.
    """
    fakes.FakeLLM.replies = ["We open at nine in the morning.", "Yes, Saturday too."]
    fakes.FakeTTS.chunk_delay_s = 0.02

    session = VoiceSession("call-echo-2", build_config(first_message=""), CREDENTIALS)
    pump = start_transport(session)
    try:
        await session._on_turn_committed("What time do you open?", "silence", "en-US")
        await wait_until_audible(session)

        session._on_transcript(
            Transcript(
                text="actually what about Saturday",
                is_final=True,
                endpoint=True,
                provider="deepgram",
            )
        )

        assert session.turn_detector.has_pending_text, (
            "a genuine interruption was suppressed as echo"
        )
        assert "saturday" in session.turn_detector.current_text.lower()
    finally:
        pump.cancel()
        await session.aclose()


# --------------------------------------------------------------------------- #
#  Silence re-prompt ("Are you still there?")
# --------------------------------------------------------------------------- #

#: ~3.5s of fake TTS audio at 60ms/char - longer than the silence window below.
LONG_GREETING = "Hello, thanks for picking up, this is a test call for you."


def _silence_prompt_times(session: VoiceSession) -> list[float]:
    times: list[float] = []

    def record(event) -> None:
        if event.data.get("action") == "prompt":
            times.append(time.monotonic())

    session.events.subscribe(EventType.SILENCE_TIMEOUT, record)
    return times


async def _start_and_wait_for_greeting(session: VoiceSession) -> float:
    """Start the session, let the greeting play out, return when it ended."""
    await session.start()
    assert await wait_for(lambda: session.playback.played_ms > 0)
    assert await wait_for(
        lambda: not session.playback.is_draining and session.state is SessionState.LISTENING,
        timeout=8.0,
    ), "greeting never finished playing"
    return time.monotonic()


@pytest.mark.asyncio
async def test_no_reprompt_right_after_a_long_greeting_on_an_outbound_call():
    """The silence clock must not count ring time or the agent's own speech.

    Outbound sessions are created while the phone rings, and the greeting
    itself can outlast the silence window. Counting either as caller silence
    fired "Are you still there?" the moment the greeting finished.
    """
    config = build_config(first_message=LONG_GREETING)
    config.turn_detection.silence_timeout_ms = 1_000
    session = VoiceSession("call-silence-1", config, CREDENTIALS)
    prompts = _silence_prompt_times(session)
    # The phone rang for half a minute before the callee picked up.
    session.turn_detector._last_speech_at -= 30.0
    session._media_ready = True
    pump = start_transport(session)
    try:
        greeting_done = await _start_and_wait_for_greeting(session)
        assert not prompts, "re-prompt fired while the greeting was still playing"

        await asyncio.sleep(0.6)
        assert not prompts, (
            f"re-prompt fired {prompts[0] - greeting_done:.2f}s after the greeting ended"
        )
    finally:
        pump.cancel()
        await session.aclose()


@pytest.mark.asyncio
async def test_reprompt_still_fires_after_real_caller_silence():
    """Genuine silence after the agent finished still gets a re-prompt."""
    config = build_config(first_message=LONG_GREETING)
    config.turn_detection.silence_timeout_ms = 1_000
    session = VoiceSession("call-silence-2", config, CREDENTIALS)
    prompts = _silence_prompt_times(session)
    session._media_ready = True
    pump = start_transport(session)
    try:
        greeting_done = await _start_and_wait_for_greeting(session)

        assert await wait_for(lambda: bool(prompts), timeout=4.0), "re-prompt never fired"
        waited = prompts[0] - greeting_done
        # One silence window, give or take the monitor's 0.5s tick.
        assert 0.9 <= waited <= 2.0, f"re-prompt fired {waited:.2f}s after the agent finished"
        # The event is emitted before the line is synthesised, so the prompt
        # reaching TTS is a separate condition to wait for.
        assert await wait_for(lambda: "Are you still there?" in fakes.FakeTTS.spoken)
    finally:
        pump.cancel()
        await session.aclose()
