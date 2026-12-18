"""Unit tests for the pure logic underneath the engine.

These cover the pieces where a subtle bug is silent in integration but audible
on a call: resampling, sentence chunking, endpoint heuristics, breaker
behaviour, and credential encryption.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import pytest

from core.config.schemas import ProviderChain, ProviderLink
from core.engine.audio import FrameSlicer, PlaybackBuffer, resample_pcm16, rms, silence
from core.engine.text import SentenceChunker, strip_markup, truncate_at_played
from core.engine.turn import looks_complete
from core.providers.base import AudioFormat
from core.providers.chain import CircuitBreaker


# --------------------------------------------------------------------------- #
#  Audio
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "source_rate,target_rate",
    [(8_000, 16_000), (16_000, 8_000), (24_000, 8_000), (16_000, 24_000)],
)
def test_resampling_preserves_duration(source_rate: int, target_rate: int):
    """A resample must change the sample count, not the wall-clock duration."""
    source = AudioFormat(sample_rate=source_rate)
    target = AudioFormat(sample_rate=target_rate)
    pcm = silence(100, source)  # 100 ms

    out = resample_pcm16(pcm, source_rate, target_rate)

    assert target.duration_ms(len(out)) == pytest.approx(100, abs=2)


def test_resampling_is_a_noop_at_the_same_rate():
    pcm = silence(20, AudioFormat(sample_rate=16_000))
    assert resample_pcm16(pcm, 16_000, 16_000) is pcm


def test_resampling_tolerates_an_odd_byte_count():
    """A truncated frame must not corrupt the output or raise."""
    pcm = silence(20, AudioFormat(sample_rate=16_000)) + b"\x01"
    out = resample_pcm16(pcm, 16_000, 8_000)
    assert len(out) % 2 == 0


def test_rms_distinguishes_silence_from_signal():
    import struct

    quiet = silence(20, AudioFormat(sample_rate=16_000))
    loud = b"".join(struct.pack("<h", 12_000) for _ in range(320))

    assert rms(quiet) == 0.0
    assert rms(loud) > 0.3


# --------------------------------------------------------------------------- #
#  Playback buffer — the barge-in mechanism
# --------------------------------------------------------------------------- #


def test_playback_buffer_tracks_what_was_delivered():
    fmt = AudioFormat(sample_rate=24_000)
    buffer = PlaybackBuffer(fmt)
    buffer.push(silence(100, fmt))

    chunk = buffer.read_nowait(fmt.bytes_per_second // 100)  # 10 ms
    assert chunk

    # played_ms is what the truncation point is measured against, so it must
    # count only bytes actually handed to the transport.
    assert buffer.played_ms == pytest.approx(10, abs=1)
    assert buffer.pending_ms == pytest.approx(90, abs=1)


def test_playback_buffer_clear_discards_undelivered_audio():
    fmt = AudioFormat(sample_rate=24_000)
    buffer = PlaybackBuffer(fmt)
    buffer.push(silence(500, fmt))

    dropped = buffer.clear()

    assert dropped > 0
    assert buffer.pending_bytes == 0
    assert not buffer.is_draining


def test_frame_slicer_emits_exact_frames_and_keeps_the_remainder():
    slicer = FrameSlicer(100)

    assert slicer.push(b"x" * 250) == [b"x" * 100, b"x" * 100]
    assert slicer.push(b"x" * 60) == [b"x" * 100]

    tail = slicer.flush()
    assert len(tail) == 100  # zero-padded


# --------------------------------------------------------------------------- #
#  Text pipeline
# --------------------------------------------------------------------------- #


def test_chunker_emits_the_first_chunk_early():
    """Time-to-first-audio matters more than the first chunk being a full sentence."""
    chunker = SentenceChunker(min_chars=60, first_chunk_min_chars=12)
    chunks = chunker.push("Hello there! ")
    assert chunks == ["Hello there!"]


def test_chunker_does_not_split_on_abbreviations_or_decimals():
    chunker = SentenceChunker(first_chunk_min_chars=5)
    chunks = chunker.push("Dr. Smith charged 3.5 percent last year. ")
    # One sentence, not four fragments.
    assert chunks == ["Dr. Smith charged 3.5 percent last year."]


def test_chunker_breaks_a_run_on_at_a_clause_boundary():
    """A model producing no punctuation must not stall time-to-audio forever."""
    chunker = SentenceChunker(min_chars=20, first_chunk_min_chars=10, max_chars=60)
    chunks = chunker.push("this is a very long run on sentence, that never ends properly and keeps going")
    assert chunks
    assert all(len(c) <= 70 for c in chunks)


def test_strip_markup_removes_what_tts_would_read_aloud():
    text = strip_markup("**Bold** and `code` and [link](http://x) and 🎉\n# Heading")
    assert "*" not in text
    assert "`" not in text
    assert "http" not in text
    assert "🎉" not in text
    assert "Bold" in text and "link" in text


def test_truncate_at_played_is_proportional():
    text = "one two three four five six seven eight nine ten"
    assert truncate_at_played(text, 1.0) == text
    assert truncate_at_played(text, 0.0) == ""
    assert len(truncate_at_played(text, 0.5).split()) == 5


# --------------------------------------------------------------------------- #
#  Endpoint heuristic
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "text,complete",
    [
        ("Yes, that works for me.", True),
        ("What time?", True),
        ("okay", True),
        ("I was wondering if you could", False),
        # Unpunctuated and short is no longer the same as finished: STT sends
        # these mid-answer, and treating them as complete is what cut callers
        # off partway through a time, a name or a phone number.
        ("twelve thirty", False),
        ("Ravi Kumar", False),
        ("415 555 1234", False),
        ("我想预约。", True),
        ("send it to me and", False),
    ],
)
def test_sentence_completeness_heuristic(text: str, complete: bool):
    assert looks_complete(text) is complete


# --------------------------------------------------------------------------- #
#  Circuit breaker
# --------------------------------------------------------------------------- #


def test_breaker_opens_after_the_threshold_then_half_opens():
    breaker = CircuitBreaker(key="test", threshold=3, cooldown_s=0.2)

    breaker.record_failure("boom")
    breaker.record_failure("boom")
    assert not breaker.is_open, "must not bench a provider on transient errors"

    breaker.record_failure("boom")
    assert breaker.is_open

    import time

    time.sleep(0.25)
    # After cooldown the breaker lets one probe through rather than staying
    # open forever — otherwise a recovered provider is never used again.
    assert not breaker.is_open
    assert breaker.is_half_open

    breaker.record_success(50.0)
    assert not breaker.is_open
    assert breaker.consecutive_failures == 0


def test_breaker_success_rate_and_latency_ema():
    breaker = CircuitBreaker(key="test")
    for _ in range(8):
        breaker.record_success(100.0)
    breaker.record_failure("boom")

    assert breaker.total_calls == 9
    assert breaker.success_rate == pytest.approx(8 / 9)
    assert breaker.ema_latency_ms == pytest.approx(100.0, abs=1)


# --------------------------------------------------------------------------- #
#  Provider chain config
# --------------------------------------------------------------------------- #


def test_chain_rejects_an_all_disabled_ladder():
    """A chain with nothing enabled would silently fail every call."""
    with pytest.raises(ValueError, match="at least one enabled"):
        ProviderChain(
            links=[
                ProviderLink(provider="deepgram", enabled=False),
                ProviderLink(provider="openai", enabled=False),
            ]
        )


def test_chain_primary_is_the_first_link():
    chain = ProviderChain(
        links=[ProviderLink(provider="elevenlabs"), ProviderLink(provider="cartesia")]
    )
    assert chain.primary.provider == "elevenlabs"
    assert len(chain.enabled_links()) == 2


# --------------------------------------------------------------------------- #
#  Credential vault
# --------------------------------------------------------------------------- #


def test_vault_round_trip_and_masking(monkeypatch):
    monkeypatch.setenv("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

    # Settings and the Fernet instance are both cached; clear them so the test
    # key is picked up.
    from core.config.settings import get_settings

    get_settings.cache_clear()
    from control_plane import crypto

    crypto._fernet.cache_clear()

    secret = "sk-proj-abcdefghijklmnop9876"
    ciphertext = crypto.encrypt(secret)

    assert secret not in ciphertext
    assert crypto.decrypt(ciphertext) == secret

    hint = crypto.mask(secret)
    assert hint.endswith("9876")
    assert "abcdefghijklmnop" not in hint

    get_settings.cache_clear()
    crypto._fernet.cache_clear()


def test_vault_rejects_an_empty_secret(monkeypatch):
    from control_plane.crypto import VaultError, encrypt

    with pytest.raises(VaultError):
        encrypt("")


# --------------------------------------------------------------------------- #
#  Language registry
# --------------------------------------------------------------------------- #


def test_language_lookup_is_forgiving_about_format():
    from core.config import languages

    assert languages.get("zh-CN").code == "zh-CN"
    assert languages.get("zh_cn").code == "zh-CN"
    assert languages.get("ZH-cn").code == "zh-CN"
    assert languages.get("zh").base == "zh"
    # A bad locale must never take a call down.
    assert languages.get("klingon").code == "en-US"
    assert languages.get(None).code == "en-US"


def test_provider_language_codes_differ_per_vendor():
    """The whole reason the registry stores per-provider codes."""
    from core.config import languages

    mandarin = languages.get("zh-CN")
    assert mandarin.code_for("google") == "cmn-Hans-CN"
    assert mandarin.code_for("deepgram") == "zh-CN"
    assert mandarin.code_for("elevenlabs") == "zh"


def test_rtl_languages_are_flagged():
    from core.config import languages

    assert languages.get("ar-SA").rtl is True
    assert languages.get("en-US").rtl is False


# --------------------------------------------------------------------------- #
#  Prompt assembly
# --------------------------------------------------------------------------- #


def test_prompt_substitutes_variables_and_flags_the_missing_ones():
    from core.config.prompt import missing_variables, substitute

    text = "Call {{name}} about {{order}}."
    assert substitute(text, {"name": "Jo", "order": "A1"}) == "Call Jo about A1."

    # An unfilled placeholder is left intact rather than blanked, so it shows up
    # in the transcript instead of leaving a silent hole in the sentence.
    assert substitute(text, {"name": "Jo"}) == "Call Jo about {{order}}."
    assert missing_variables(text, {"name": "Jo"}) == ["order"]


def test_response_length_caps_max_tokens():
    from core.config.schemas import AgentConfig

    config = AgentConfig(name="T", max_tokens=4000, response_length="terse")
    # The response-length setting is a real ceiling, not a hint.
    assert config.effective_max_tokens == 60


# --------------------------------------------------------------------------- #
#  Deepgram socket message shapes
# --------------------------------------------------------------------------- #


def test_deepgram_handles_every_message_shape():
    """Deepgram multiplexes message types with incompatible shapes.

    Only `Results` carries `channel` as an object. `SpeechStarted` and
    `UtteranceEnd` carry it as a *list* of channel indices. Assuming a dict
    crashed the reader task on the first VAD event of a real call, which
    silently killed transcription for the rest of the conversation.
    """
    from core.providers.stt.deepgram import DeepgramStream

    stream = DeepgramStream.__new__(DeepgramStream)  # no socket needed
    stream._provider = "deepgram"
    stream._queue = __import__("asyncio").Queue()

    # These must not raise.
    stream._handle({"type": "Metadata", "request_id": "x"})
    stream._handle({"type": "SpeechStarted", "channel": [0, 1], "timestamp": 1.2})
    assert stream._queue.empty()

    stream._handle({"type": "UtteranceEnd", "channel": [0, 1], "last_word_end": 3.4})
    marker = stream._queue.get_nowait()
    assert marker.endpoint is True
    assert marker.is_empty, "an UtteranceEnd carries no words"

    stream._handle(
        {
            "type": "Results",
            "is_final": True,
            "speech_final": True,
            "channel": {"alternatives": [{"transcript": "hello there", "confidence": 0.98}]},
        }
    )
    result = stream._queue.get_nowait()
    assert result.text == "hello there"
    assert result.is_final and result.endpoint


def test_bare_endpoint_marker_still_closes_a_turn():
    """An empty UtteranceEnd must not be discarded by the is_empty guards."""
    from core.config.schemas import TurnDetectionConfig
    from core.engine.turn import TurnDetector
    from core.providers.base import Transcript

    config = TurnDetectionConfig()
    detector = TurnDetector(config)
    detector.on_transcript(Transcript(text="book me a table", is_final=True))

    # No words, but it is the provider saying "they stopped talking".
    detector.on_transcript(Transcript(text="", is_final=True, endpoint=True))

    # The marker must arm the endpoint - that is what this test guards, and
    # what the `is_empty` early return used to swallow.
    assert detector._provider_endpoint, "the empty UtteranceEnd was discarded"

    # It no longer *commits* on the spot. "book me a table" carries no terminal
    # punctuation and could well continue ("...for four"), so it gets the
    # incomplete-sentence window before the provider is believed. See
    # tests/test_turn_endpointing.py for why.
    assert not detector.evaluate().should_commit

    detector._last_speech_at -= config.incomplete_sentence_silence_ms / 1000
    decision = detector.evaluate()
    assert decision.should_commit
    assert decision.text == "book me a table"
    assert decision.reason == "provider_endpoint"


# --------------------------------------------------------------------------- #
#  Settings — .env parsing
# --------------------------------------------------------------------------- #


def test_blank_env_values_fall_back_to_defaults(monkeypatch):
    """A key present in .env but empty must mean "not configured".

    Both of these were real failures: `.env.example` ships keys blank so
    operators can see they exist, and pydantic-settings treats an empty value
    as a real one. `DATABASE_URL=` handed SQLAlchemy an unparseable empty URL
    and the API would not boot.
    """
    from core.config.settings import Settings

    # Init kwargs use the *field* name, not the env-var name, and they
    # outrank whatever is in the developer's real .env.
    settings = Settings(
        database_url="",
        master_key="",
        api_key="",
        livekit_url="",
        sip_trunk_id="   ",
    )

    assert settings.database_url.startswith("sqlite+aiosqlite:///")
    assert settings.master_key is None
    assert settings.api_key is None
    assert settings.livekit_url is None
    assert settings.sip_trunk_id is None
    assert settings.livekit_configured is False


# --------------------------------------------------------------------------- #
#  Schema portability — SQLite vs Postgres
# --------------------------------------------------------------------------- #


def test_boolean_column_default_renders_per_dialect():
    """`DEFAULT 1` is valid on SQLite and a hard error on Postgres.

    Postgres types the column BOOLEAN and rejects an integer literal outright
    ("column is of type boolean but expression is of type integer"), so the
    additive-migration path in `_ensure_schema` produced DDL that could never
    run there. SQLite's rendering is asserted too: it has always emitted 1/0 and
    changing it would rewrite DDL for every existing self-hosted database.
    """
    from sqlalchemy.dialects import postgresql, sqlite

    from control_plane.db.models import Workspace
    from control_plane.db.session import _add_column_ddl

    table = Workspace.__table__
    column = table.c.is_active

    assert "DEFAULT 1" in _add_column_ddl(table, column, sqlite.dialect())
    assert "DEFAULT TRUE" in _add_column_ddl(table, column, postgresql.dialect())


def test_cors_origins_parses_a_plain_comma_list(monkeypatch):
    """`CORS_ORIGINS=http://localhost:3000` must not be JSON-decoded.

    Declaring the field as `list[str]` made pydantic-settings try to JSON-parse
    the value at source level, before any validator ran — so the natural .env
    form raised a JSONDecodeError and the API refused to start.
    """
    from core.config.settings import Settings

    assert Settings(cors_origins="http://localhost:3000").cors_origin_list == [
        "http://localhost:3000"
    ]
    assert Settings(
        cors_origins="http://localhost:3000, https://app.example.com"
    ).cors_origin_list == ["http://localhost:3000", "https://app.example.com"]


# --------------------------------------------------------------------------- #
#  Barge-in echo guard
# --------------------------------------------------------------------------- #


def _loud_speech(ms: float = 500.0):
    """A VAD verdict that would trip barge-in on its own."""
    from core.engine.vad import VADResult

    return VADResult(
        is_speech=True, energy=0.2, noise_floor=0.025, snr=8.0,
        speech_duration_ms=ms,
    )


def test_agent_echo_does_not_interrupt_the_agent():
    """A PSTN leg has no echo cancellation, so the agent hears itself.

    On a live inbound call this truncated the greeting at played_ms=200 and the
    caller heard nothing at all.
    """
    from core.config.schemas import BargeInConfig
    from core.engine.turn import BargeInGate

    # With require_transcript on (the default, and correct for telephony)
    # energy alone never interrupts, however loud or late.
    gate = BargeInGate(BargeInConfig())
    assert not gate.evaluate(_loud_speech(), "", played_ms=200.0).should_interrupt
    assert not gate.evaluate(_loud_speech(), "", played_ms=5_000.0).should_interrupt

    # On a leg with echo cancellation an operator can allow energy-only
    # barge-in; the echo window still guards the opening moments.
    gate = BargeInGate(BargeInConfig(require_transcript=False))
    assert not gate.evaluate(_loud_speech(), "", played_ms=200.0).should_interrupt
    assert gate.evaluate(_loud_speech(), "", played_ms=900.0).should_interrupt


def test_echoed_transcript_is_not_an_interruption():
    """Echo also transcribes - as the agent's own words."""
    from core.config.schemas import BargeInConfig
    from core.engine.turn import BargeInGate

    agent_line = "Good day, Smile Dental Care, how can I help you?"

    gate = BargeInGate(BargeInConfig())
    # STT hearing the agent back, slightly degraded by the codec.
    assert not gate.evaluate(
        _loud_speech(), "good day smile dental care how can I help",
        played_ms=1500.0, agent_text=agent_line,
    ).should_interrupt

    # A real caller says something else entirely, even mid-utterance.
    gate = BargeInGate(BargeInConfig())
    assert gate.evaluate(
        _loud_speech(), "actually I need to reschedule my appointment",
        played_ms=1500.0, agent_text=agent_line,
    ).should_interrupt


def test_echo_guard_does_not_block_a_genuine_early_interruption():
    """Inside the echo window a distinct transcript still gets through.

    Otherwise the guard would make the agent un-interruptible for its whole
    700 ms window, which is exactly when people cut in on a greeting they have
    heard before.

    ``played_ms`` is 500 rather than 150: comfortably inside the echo window,
    which is what this test is about, but past ``BargeInGate.MIN_AUDIBLE_MS``.
    Below that floor nothing interrupts at all, because words transcribed that
    early describe speech from before the agent opened its mouth - see
    ``test_transcript_does_not_interrupt_before_the_caller_has_heard_anything``.
    A caller talking over the greeting from its first syllable is now held off
    until 400 ms rather than 150 ms; the reply they cut into is the same one.
    """
    from core.config.schemas import BargeInConfig
    from core.engine.turn import BargeInGate

    gate = BargeInGate(BargeInConfig())
    decision = gate.evaluate(
        _loud_speech(), "stop I just want the opening hours",
        played_ms=500.0, agent_text="Good day, Smile Dental Care, how can I help you?",
    )
    assert decision.should_interrupt
    assert decision.reason == "speech_with_transcript"
    assert 500.0 < BargeInConfig().echo_guard_ms, "must still be inside the echo window"


@pytest.mark.asyncio
async def test_abandoned_tts_socket_is_drained_before_it_is_reused():
    """A pooled Deepgram socket must never carry one sentence's audio into the next.

    Deepgram's ``/v1/speak`` sockets are pooled across sentences. When the
    engine stops consuming a sentence - barge-in, or a new caller turn
    superseding the reply - the rest of that sentence's audio and its
    ``Flushed`` marker are already in the client's receive buffer. Releasing
    the socket there meant the next sentence sent its ``Speak``, read the
    *previous* sentence's leftovers, played them, and stopped at the stale
    ``Flushed`` before any of its own audio arrived.

    The offset never healed: after the first interruption every reply was one
    sentence behind for the rest of the call, which is heard as the agent
    answering the previous question, with a click at each splice.
    """
    import asyncio
    import json

    import aiohttp

    from core.providers.base import VoiceSettings
    from core.providers.tts.deepgram import DeepgramTTS

    class Msg:
        def __init__(self, type_, data):
            self.type, self.data = type_, data

    class FakeSocket:
        """Faithful on the one point that matters: frames the server has already
        sent stay in the client's buffer, whatever it is told afterwards."""

        def __init__(self) -> None:
            self.closed = False
            self.inbox: asyncio.Queue = asyncio.Queue()
            self.text = "?"

        async def send_str(self, payload: str) -> None:
            message = json.loads(payload)
            kind = message["type"]
            if kind == "Speak":
                self.text = message["text"]
            elif kind == "Flush":
                for index in range(5):
                    self.inbox.put_nowait(
                        Msg(aiohttp.WSMsgType.BINARY, f"{self.text}{index}".encode())
                    )
                self.inbox.put_nowait(
                    Msg(aiohttp.WSMsgType.TEXT, json.dumps({"type": "Flushed"}))
                )
            elif kind == "Clear":
                self.inbox.put_nowait(
                    Msg(aiohttp.WSMsgType.TEXT, json.dumps({"type": "Cleared"}))
                )

        async def receive(self):
            return await self.inbox.get()

        async def close(self) -> None:
            self.closed = True

    socket = FakeSocket()

    async def connect(*args, **kwargs):
        return socket

    tts = DeepgramTTS(credential="k", model="aura-2-thalia-en")
    tts._http.ws_connect = connect  # type: ignore[method-assign]
    voice = VoiceSettings(sample_rate=24_000)

    # Sentence A: the caller interrupts two frames in, so it is abandoned.
    first = tts.stream("A", voice=voice)
    heard = []
    async for chunk in first:
        heard.append(chunk.data)
        if len(heard) == 2:
            break
    await first.aclose()

    # Let the background reclaim finish draining before the socket is reused.
    for _ in range(50):
        await asyncio.sleep(0)

    # Sentence B: a brand new sentence, on the socket that just came back.
    played = [chunk.data async for chunk in tts.stream("B", voice=voice) if chunk.data]

    assert heard == [b"A0", b"A1"]
    assert played == [b"B0", b"B1", b"B2", b"B3", b"B4"], (
        f"sentence B played {played} - audio from the abandoned sentence leaked into it"
    )


@pytest.mark.parametrize(
    "heard",
    ["haan", "haan ji", "achha", "theek hai।", "हाँ जी", "ठीक है", "சரி", "సరే", "ಹೌದು", "ho"],
)
def test_indian_acknowledgements_do_not_interrupt_the_agent(heard: str):
    """"haan", "achha", "theek hai" while the agent talks mean "go on"."""
    from core.config.schemas import BargeInConfig
    from core.engine.turn import BargeInGate

    gate = BargeInGate(BargeInConfig())
    decision = gate.evaluate(
        _loud_speech(), heard, played_ms=1500.0, agent_text="Aapka appointment kal subah hai."
    )
    assert not decision.should_interrupt


@pytest.mark.parametrize("word", ["haan", "nahi", "achha", "सरी", "சரி", "అవును"])
def test_indian_one_word_answers_end_the_turn(word: str):
    # "सरी" is not a word: it guards against the list matching everything.
    assert looks_complete(word) is (word != "सरी")


# --------------------------------------------------------------------------- #
#  Prompt variables
# --------------------------------------------------------------------------- #


def test_typed_variables_are_stringified_on_assignment():
    """The worker merges dispatch variables by assignment; JSON types must not crash it."""
    from core.config.schemas import AgentConfig, RuntimeOverrides

    config = AgentConfig(name="Vars", variables={"seed": 1})
    config.variables = {
        **config.variables,
        "age": 42,
        "vip": False,
        "score": 0.5,
        "tags": ["a", "b"],
        "missing": None,
    }
    assert config.variables == {
        "seed": "1",
        "age": "42",
        "vip": "false",
        "score": "0.5",
        "tags": '["a", "b"]',
    }
    assert RuntimeOverrides(variables={"n": 7}).variables == {"n": "7"}
