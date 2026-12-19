"""Ringing, disclosure, PIN capture and STT cost on a live :class:`VoiceSession`."""

from __future__ import annotations

import asyncio
import contextlib
import time
from types import SimpleNamespace

import pytest

from core.config.prompt import NON_NEGOTIABLE
from core.engine.events import EventType
from core.engine.session import SessionState, VoiceSession
from core.providers.base import AudioChunk, AudioFormat, ProviderError, Transcript
from tests import fakes
from tests.fakes import quiet, speech, tone
from tests.test_engine import (  # noqa: F401 - _clean_state is an autouse fixture
    CREDENTIALS,
    _clean_state,
    build_config,
    feed,
    start_transport,
    wait_for,
    wait_until_audible,
)

PROMPT = "Are you still there?"
DISCLOSURE = "This is an AI assistant calling for Asha, and the call is recorded."


@contextlib.asynccontextmanager
async def running(session: VoiceSession):
    """Run a session with a transport reading its audio; always tear it down."""
    pump = start_transport(session)
    try:
        yield
    finally:
        pump.cancel()
        await session.aclose()


def seen(session: VoiceSession, kind: EventType) -> bool:
    return any(e.type is kind for e in session.events.history())


async def live_quiet(session: VoiceSession, until, *, timeout: float = 8.0) -> bool:
    """A silent caller on an open line, in real time, until ``until()``."""
    deadline = time.monotonic() + timeout
    frame = quiet(20)
    while not until() and time.monotonic() < deadline:
        await session.push_audio(frame)
        await asyncio.sleep(0.02)
    return until()


# --------------------------------------------------------------------------- #
#  E1: nothing happens while the phone rings
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("wait_for_greeting", [False, True])
async def test_a_25s_ring_produces_no_prompt_and_the_clock_starts_at_the_answer(wait_for_greeting):
    config = build_config(first_message="Hi.", wait_for_greeting=wait_for_greeting)
    config.turn_detection.silence_timeout_ms = 1_000
    session = VoiceSession("ring", config, CREDENTIALS, direction="outbound", await_answer=True)
    await asyncio.wait_for(session.start(), timeout=1.0)  # does not wait for the answer
    async with running(session):
        # 25 s of ringing, with early media: the ringback tone.
        for attr in ("_last_speech_at", "_agent_active_at"):
            setattr(session.turn_detector, attr, time.monotonic() - 25.0)
        session.metrics.started_at -= 25.0
        for _ in range(3):  # three ticks of the monitor loop
            await feed(session, tone(500))
            await asyncio.sleep(0.5)

        assert fakes.FakeTTS.spoken == []
        assert session.answered_at is None
        assert fakes.FakeSTT.last_stream is None  # a socket without audio would be closed
        assert not seen(session, EventType.SILENCE_TIMEOUT)

        session.mark_answered()
        answered = time.monotonic()
        await feed(session, quiet(60))
        assert await wait_for(lambda: PROMPT in fakes.FakeTTS.spoken)
        assert fakes.FakeTTS.spoken[-2:] == ([PROMPT] if wait_for_greeting else ["Hi.", PROMPT])
        assert time.monotonic() - answered >= 1.0


async def test_ring_time_does_not_count_towards_the_call_limit():
    config = build_config(first_message="Hi.", max_call_duration_s=30)
    session = VoiceSession("ring-limit", config, CREDENTIALS, await_answer=True)
    await session.start()
    async with running(session):
        session.metrics.started_at -= 25.0
        session.mark_answered()
        session.metrics.started_at -= 10.0  # 35 s in all, 10 s of them talking
        session.answered_at -= 10.0
        await asyncio.sleep(1.2)
        assert session.state is not SessionState.ENDED


async def test_an_unanswered_call_can_be_torn_down():
    session = VoiceSession("no-answer", build_config(), CREDENTIALS, await_answer=True)
    await session.start()
    await asyncio.wait_for(session.aclose(), timeout=2.0)
    assert session.answered_at is None
    assert fakes.FakeTTS.spoken == []


@pytest.mark.parametrize("first_message", ["Hi.", ""])
async def test_without_a_ring_phase_the_first_caller_audio_is_the_answer(first_message):
    config = build_config(first_message=first_message, wait_for_greeting=True)
    session = VoiceSession("inbound", config, CREDENTIALS)
    await session.start()
    async with running(session):
        assert session.answered_at is None
        await feed(session, quiet(20))
        assert session.answered_at is not None
        assert seen(session, EventType.CALL_ANSWERED)


async def test_the_improvised_greeting_also_waits_for_the_answer():
    session = VoiceSession("improv", build_config(first_message=""), CREDENTIALS, await_answer=True)
    await session.start()
    async with running(session):
        await asyncio.sleep(0.2)
        assert fakes.FakeLLM.calls == 0
        session.mark_answered()
        assert await wait_for(lambda: fakes.FakeLLM.calls == 1)


@pytest.mark.parametrize("cause", ["silence_timeout", "max_duration"])
@pytest.mark.parametrize("closing", ["", "Goodbye."])
async def test_the_engine_hanging_up_by_itself_closes_everything(cause, closing):
    """The monitor loop used to cancel itself halfway through ``aclose()``."""
    config = build_config(first_message="Hi.", end_call_message=closing)
    config.turn_detection.silence_timeout_ms = 1_000
    config.turn_detection.max_silence_prompts = 0
    session = VoiceSession("self-hangup", config, CREDENTIALS)
    session._media_ready = True
    pump = start_transport(session)
    await session.start()
    if cause == "max_duration":
        session.metrics.started_at -= config.max_call_duration_s
        session.answered_at -= config.max_call_duration_s
    assert await wait_for(lambda: seen(session, EventType.SESSION_ENDED))
    assert fakes.FakeSTT.last_stream.closed
    assert session._monitor_task.done() or await wait_for(session._monitor_task.done)
    assert not session._monitor_task.cancelled()
    (ended,) = [e for e in session.events.history() if e.type is EventType.CALL_ENDED_BY_AGENT]
    assert ended.data["reason"] == cause
    assert (closing in fakes.FakeTTS.spoken) is bool(closing)
    pump.cancel()


# --------------------------------------------------------------------------- #
#  The transport reports the answer
# --------------------------------------------------------------------------- #


async def test_transport_reports_the_answer_from_the_sip_status():
    from worker.transport import LiveKitTransport

    session = VoiceSession("sip", build_config(), CREDENTIALS, await_answer=True)
    transport = LiveKitTransport(SimpleNamespace(), session)
    callee = SimpleNamespace(identity="caller-1", attributes={})

    for status in ("dialing", "ringing", "automation"):
        callee.attributes["sip.callStatus"] = status
        transport._check_answered(callee)
    assert session.answered_at is None

    callee.attributes["sip.callStatus"] = "active"
    transport._check_answered(callee)
    assert session.answered_at is not None
    await session.aclose()


# --------------------------------------------------------------------------- #
#  Non-interruptible first message
# --------------------------------------------------------------------------- #


async def test_a_disclosure_cannot_be_interrupted_and_the_caller_is_answered_after():
    # Synthesis only twice as fast as speech, so that the caller talks both while
    # the line is still being rendered (barge-in) and while its tail plays out.
    fakes.FakeTTS.chunk_delay_s = 0.05
    config = build_config(first_message=DISCLOSURE)
    config.barge_in.echo_guard_ms = 0
    session = VoiceSession("disclosure", config, CREDENTIALS, first_message_interruptible=False)
    session._media_ready = True
    done: list[float] = []
    session.events.subscribe(
        EventType.DISCLOSURE_COMPLETED, lambda _: done.append(session.playback.played_ms)
    )
    await session.start()
    async with running(session):
        await wait_until_audible(session)
        # A whole, finished caller turn, spoken over the disclosure.
        fakes.FakeSTT.last_stream.inject("Who is calling me right now?")
        await asyncio.sleep(0.05)
        await feed(session, speech(1_000) + quiet(1_500))
        assert session.playback.is_draining, "the disclosure was cut"
        assert fakes.FakeLLM.calls == 0
        assert not done

        assert await live_quiet(session, lambda: bool(done) and fakes.FakeLLM.calls == 1)
        assert not seen(session, EventType.USER_INTERRUPTED_AGENT)
        assert not seen(session, EventType.AGENT_SPEECH_TRUNCATED)

        agent, caller = session.context.transcript[:2]
        assert (agent.text, agent.interrupted) == (DISCLOSURE, False)
        assert caller.text == "Who is calling me right now?"


async def test_the_caller_can_interrupt_again_after_the_disclosure():
    config = build_config(first_message="This is an AI assistant.")
    config.barge_in.echo_guard_ms = 0
    session = VoiceSession("after", config, CREDENTIALS, first_message_interruptible=False)
    session._media_ready = True
    await session.start()
    async with running(session):
        assert await wait_for(lambda: seen(session, EventType.DISCLOSURE_COMPLETED))
        fakes.FakeTTS.chunk_delay_s = 0.05
        say = asyncio.create_task(session.say("Here is a much longer line that can be interrupted."))
        assert await wait_for(lambda: session.state is SessionState.SPEAKING)
        await wait_until_audible(session, ms=600)
        fakes.FakeSTT.last_stream.inject("Wait, stop there please")
        await asyncio.sleep(0.05)
        await feed(session, speech(1_000))
        assert seen(session, EventType.USER_INTERRUPTED_AGENT)
        await asyncio.gather(say, return_exceptions=True)


async def test_an_undelivered_disclosure_is_not_reported_as_completed(monkeypatch):
    config = build_config(first_message="This is an AI assistant.")

    # The caller hangs up before it has played.
    session = VoiceSession("gone", config, CREDENTIALS, first_message_interruptible=False)
    session._media_ready = True
    await session.start()
    async with running(session):
        session.mark_caller_gone()
        assert await wait_for(lambda: not session._floor_held)
        await asyncio.sleep(0.5)
        assert not seen(session, EventType.DISCLOSURE_COMPLETED)

    # The voice provider dies halfway through the sentence.
    async def breaks(self, text, *, voice=None, language=None):
        yield AudioChunk(data=tone(200, sample_rate=24_000), fmt=AudioFormat(sample_rate=24_000))
        raise ProviderError("socket closed", provider=self.id)

    monkeypatch.setattr(fakes.FakeTTS, "stream", breaks)
    session = VoiceSession("broken", config, CREDENTIALS, first_message_interruptible=False)
    session._media_ready = True
    await session.start()
    async with running(session):
        assert await wait_for(lambda: not session._floor_held), "the caller must get the floor back"
        await asyncio.sleep(0.5)
        assert not seen(session, EventType.DISCLOSURE_COMPLETED)


async def test_a_disclosure_is_spoken_even_when_the_agent_waits_for_the_caller():
    config = build_config(first_message="This is an AI assistant.", wait_for_greeting=True)
    session = VoiceSession("wait", config, CREDENTIALS, first_message_interruptible=False)
    session._media_ready = True
    await session.start()
    async with running(session):
        assert "This is an AI assistant." in fakes.FakeTTS.spoken


async def test_the_session_prompt_carries_the_brief_above_the_honesty_rules():
    session = VoiceSession("ctx", build_config(), CREDENTIALS, extra_context="# This call\nCall Ravi.")
    prompt = session.context.system_prompt
    assert "Call Ravi." in prompt and prompt.endswith(NON_NEGOTIABLE)
    await session.aclose()


# --------------------------------------------------------------------------- #
#  PIN capture and system notes
# --------------------------------------------------------------------------- #


async def test_a_spoken_pin_reaches_nothing():
    session = VoiceSession("pin", build_config(first_message="Hi."), CREDENTIALS)
    session._media_ready = True
    sent: list[bytes] = []
    await session.start()
    stream = fakes.FakeSTT.last_stream
    original = stream.push_audio

    async def record(data: bytes) -> None:
        sent.append(data)
        await original(data)

    stream.push_audio = record
    async with running(session):
        stream.inject("my pin is four", endpoint=False)  # already under way
        await asyncio.sleep(0.05)
        session.set_pin_capture(True)
        await feed(session, speech(1_000))
        stream.inject("four eight two nine one")  # in flight when capture began
        assert not await live_quiet(session, lambda: fakes.FakeLLM.calls > 0, timeout=1.5)

        assert sent and not any(any(frame) for frame in sent), "the provider heard the PIN"
        assert "eight" not in str(session.snapshot())
        assert "eight" not in str([e.to_dict() for e in session.events.history()])
        assert [e.text for e in session.context.transcript] == ["Hi."]

        session.set_pin_capture(False)
        session.add_system_note("Verified caller: Asha.")
        stream.inject("What is on my calendar today?")
        assert await live_quiet(session, lambda: fakes.FakeLLM.calls == 1)
        system, *history = fakes.FakeLLM.last_messages
        assert "Verified caller: Asha." in system.content
        assert system.content.endswith(NON_NEGOTIABLE)
        assert "four" not in str(history)
        assert "Asha" not in str(session.snapshot())
        assert "Asha" not in str([e.to_dict() for e in session.events.history()])


# --------------------------------------------------------------------------- #
#  STT cost
# --------------------------------------------------------------------------- #


async def test_stt_cost_follows_the_audio_sent_and_the_provider_serving():
    session = VoiceSession("cost", build_config(first_message="Hi."), CREDENTIALS)
    session._media_ready = True
    await session.start()
    async with running(session):
        await feed(session, quiet(6_000))
        per_minute = 0.001  # FakeSTT
        assert session.metrics.cost.stt == pytest.approx(per_minute * 6 / 60)

        fakes.FakeSTT.fail = True
        await session._reopen_stt()
        await feed(session, quiet(6_000))
        assert session.metrics.cost.stt == pytest.approx((per_minute + 0.002) * 6 / 60)

        summary = session.metrics.summary()
        assert summary["cost"]["stt"] > 0
        assert summary["stt_audio_s"] == pytest.approx(12.0)


async def test_a_new_stt_stream_is_not_assumed_to_send_interims():
    session = VoiceSession("finals-only", build_config(first_message="Hi."), CREDENTIALS)
    session._media_ready = True
    await session.start()
    async with running(session):
        session.turn_detector.on_transcript(Transcript(text="haan", is_final=False))
        assert session.turn_detector._streams_interims
        fakes.FakeSTT.fail = True
        await session._reopen_stt()
        assert session.stt_chain.active_provider == "backup_stt"
        assert not session.turn_detector._streams_interims


async def test_the_stt_lag_of_a_turn_is_logged_without_its_words(caplog):
    caplog.set_level("INFO", logger="core.engine.session")
    session = VoiceSession("lag", build_config(first_message=""), CREDENTIALS)
    session._media_ready = True
    await session.start()
    async with running(session):
        await feed(session, speech(600))
        await feed(session, quiet(900))
        session.turn_detector.on_transcript(Transcript(text="Friday at four.", is_final=True, endpoint=True))
        await live_quiet(session, lambda: "stt lag" in caplog.text, timeout=3)
    lines = [r.getMessage() for r in caplog.records if "stt lag" in r.getMessage()]
    assert len(lines) == 1 and "fake_stt" in lines[0]
    assert "Friday" not in lines[0]


# --------------------------------------------------------------------------- #
#  Talking over a reply that is already synthesised
# --------------------------------------------------------------------------- #

LONG_REPLY = "We are open from nine in the morning until six in the evening on every weekday."


@contextlib.asynccontextmanager
async def playing_out(reply: str):
    """A session whose reply is fully generated but still being heard."""
    config = build_config(first_message="")
    config.barge_in.echo_guard_ms = 0
    fakes.FakeLLM.replies = [reply, "Second reply."]
    session = VoiceSession("playing-out", config, CREDENTIALS)
    session._media_ready = True
    async with running(session):
        await session.start()
        assert await wait_for(
            lambda: session.state is SessionState.LISTENING and session.playback.is_draining
        )
        await wait_until_audible(session)
        yield session


async def say_over(session: VoiceSession, text: str) -> None:
    """The caller says ``text`` in real time, and it is transcribed as they finish."""
    audio = speech(400)
    for offset in range(0, len(audio), 640):
        await session.push_audio(audio[offset : offset + 640])
        await asyncio.sleep(0.02)
    fakes.FakeSTT.last_stream.inject(text)
    await asyncio.sleep(0)


async def test_barge_in_works_while_a_finished_reply_is_still_playing():
    async with playing_out(LONG_REPLY) as session:
        await say_over(session, "Stop, just tell me the price please")
        assert await live_quiet(session, lambda: seen(session, EventType.USER_INTERRUPTED_AGENT), timeout=0.5)
        assert not session.playback.is_draining

        # The reply was already in the history: it is corrected, not added twice.
        (agent,) = session.context.transcript
        assert agent.interrupted and 0 < len(agent.text) < len(LONG_REPLY)
        assert [m.role for m in session.context.messages_for_llm()] == ["system", "assistant"]
        assert session.metrics.summary()["interruptions"] == 1

        assert await live_quiet(session, lambda: "Second reply." in fakes.FakeTTS.spoken)


@pytest.mark.parametrize("word", ["haan", "Mm.", "ठीक है।"])
async def test_a_backchannel_does_not_cut_the_agent_off(word):
    async with playing_out(LONG_REPLY) as session:
        await say_over(session, word)
        assert await live_quiet(session, lambda: not session.playback.is_draining)
        assert session.playback.played_ms >= len(LONG_REPLY) * 60 - 20
        assert fakes.FakeLLM.calls == 1
        (agent,) = session.context.transcript
        assert (agent.text.strip(), agent.interrupted) == (LONG_REPLY, False)

        # The same word once the agent has finished is an answer.
        await say_over(session, word)
        assert await live_quiet(session, lambda: fakes.FakeLLM.calls == 2)
        assert session.context.transcript[1].text == word


async def test_a_backchannel_followed_by_words_is_an_interruption():
    async with playing_out(LONG_REPLY) as session:
        await say_over(session, "haan")
        await say_over(session, "but what about Sunday?")
        assert await live_quiet(session, lambda: seen(session, EventType.USER_INTERRUPTED_AGENT), timeout=0.5)


# --------------------------------------------------------------------------- #
#  endpoint_ms
# --------------------------------------------------------------------------- #


async def test_endpoint_ms_is_measured_from_this_turns_last_speech():
    """It used to start at the end of the VAD hangover, which a fast commit beats,
    so such a turn reported 0 or the time since the turn before it."""
    config = build_config(first_message="", wait_for_greeting=True)
    session = VoiceSession("endpoint", config, CREDENTIALS)
    await session.start()
    async with running(session):
        for count in (1, 2):
            await say_over(session, "What time do you open?")
            stopped = time.monotonic()
            assert await live_quiet(session, lambda: len(session.metrics.turns) == count)
            waited = (time.monotonic() - stopped) * 1000
            endpoint = session.metrics.turns[-1].endpoint_ms
            # The sample's last syllable ends a little before the audio does.
            assert waited - 60 <= endpoint <= waited + 300
            assert await live_quiet(session, lambda: not session.playback.is_draining
                                    and session.state is SessionState.LISTENING)
            await live_quiet(session, lambda: False, timeout=1.0)
