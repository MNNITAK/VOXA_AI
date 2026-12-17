"""Sarvam STT and TTS adapters against a local fake of Sarvam's WebSockets.

The fake speaks the documented protocol (JSON frames tagged ``event`` for STT,
``type`` for TTS), so these tests pin the adapters' side of the contract:
what they send, how they map what comes back, and how failures surface to the
failover chain. No network, no API key.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import wave
from typing import Any

import pytest
from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestServer

from core.config import languages
from core.providers.base import (
    ProviderAuthError,
    ProviderBadRequest,
    ProviderError,
    VoiceSettings,
)
from core.providers.stt import sarvam as stt_mod
from core.providers.tts import sarvam as tts_mod

KEY = "sv-test-key"


# --------------------------------------------------------------------------- #
#  Fake server
# --------------------------------------------------------------------------- #


class FakeSarvam:
    """One aiohttp app serving both sockets, recording everything it receives."""

    def __init__(self) -> None:
        self.stt_queries: list[dict[str, str]] = []
        self.stt_headers: list[dict[str, str]] = []
        self.stt_audio: list[bytes] = []
        self.stt_events: list[str] = []
        #: What the STT server does right after the handshake.
        self.stt_on_connect: list[dict[str, Any]] = [
            {"event": "session.begin", "request_id": "req-1", "config": {}}
        ]
        #: Sent after the first audio frame arrives.
        self.stt_on_audio: list[dict[str, Any]] = []

        self.tts_connections = 0
        self.tts_messages: list[dict[str, Any]] = []
        #: PCM returned per flushed sentence.
        self.tts_audio = b"\x01\x00" * 800
        self.tts_wrap_wav = False
        #: Emit a `final` for a config that arrives on an already-configured socket.
        self.tts_final_on_reconfig = False
        self.tts_error: dict[str, Any] | None = None
        #: Seconds between audio frames, to let a test abandon mid-sentence.
        self.tts_frame_delay = 0.0

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/stt", self._stt)
        app.router.add_get("/tts", self._tts)
        return app

    async def _stt(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.stt_queries.append(dict(request.query))
        self.stt_headers.append(dict(request.headers))
        for msg in self.stt_on_connect:
            await ws.send_str(json.dumps(msg))

        sent_audio_reply = False
        async for msg in ws:
            if msg.type is not WSMsgType.TEXT:
                continue
            data = json.loads(msg.data)
            self.stt_events.append(data["event"])
            if data["event"] == "audio_input":
                self.stt_audio.append(base64.b64decode(data["audio"]))
                if not sent_audio_reply:
                    sent_audio_reply = True
                    for reply in self.stt_on_audio:
                        await ws.send_str(json.dumps(reply))
            elif data["event"] == "end":
                await ws.send_str(json.dumps({"event": "session.end", "request_id": "req-1"}))
        return ws

    async def _tts(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.tts_connections += 1
        configured = False
        async for msg in ws:
            if msg.type is not WSMsgType.TEXT:
                continue
            data = json.loads(msg.data)
            self.tts_messages.append(data)
            kind = data["type"]
            if kind == "config":
                if configured and self.tts_final_on_reconfig:
                    await ws.send_str(_final())
                configured = True
            elif kind == "flush":
                if self.tts_error:
                    await ws.send_str(json.dumps({"type": "error", "data": self.tts_error}))
                    continue
                payload = self.tts_audio
                if self.tts_wrap_wav:
                    payload = _wav(payload)
                    half = len(payload)
                else:
                    half = len(payload) // 2
                for chunk in (payload[:half], payload[half:]):
                    if not chunk:
                        continue
                    if self.tts_frame_delay:
                        await asyncio.sleep(self.tts_frame_delay)
                    await ws.send_str(
                        json.dumps(
                            {
                                "type": "audio",
                                "data": {
                                    "content_type": "audio/pcm",
                                    "audio": base64.b64encode(chunk).decode(),
                                },
                            }
                        )
                    )
                await ws.send_str(_final())
        return ws


def _final() -> str:
    return json.dumps({"type": "event", "data": {"event_type": "final"}})


def _wav(pcm: bytes, rate: int = 16_000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


@pytest.fixture
async def fake(monkeypatch):
    server = FakeSarvam()
    test_server = TestServer(server.app())
    await test_server.start_server()
    base = f"ws://{test_server.host}:{test_server.port}"
    monkeypatch.setattr(stt_mod, "_WS_URL", f"{base}/stt")
    monkeypatch.setattr(tts_mod, "_WS_URL", f"{base}/tts")
    yield server
    await test_server.close()


async def _collect(stream, *, until_final: bool = True, timeout: float = 2.0):
    out = []

    async def _run():
        async for transcript in stream:
            out.append(transcript)
            if until_final and transcript.is_final:
                return

    await asyncio.wait_for(_run(), timeout)
    return out


# --------------------------------------------------------------------------- #
#  STT
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_stt_streams_partials_and_finals_with_language(fake):
    fake.stt_on_audio = [
        {"event": "vad.speech_start", "utterance_idx": 0, "confidence": "0.9"},
        {"event": "transcript.partial", "utterance_idx": 0, "text": "mera order", "language": "hi-IN"},
        {
            "event": "transcript.final",
            "utterance_idx": 0,
            "text": "mera order kab aayega?",
            "language": "hi-IN",
        },
    ]
    provider = stt_mod.SarvamSTT(credential=KEY)
    stream = await provider.start_stream(language="hi-IN", detect_language=True)

    await stream.push_audio(b"\x00\x01" * 400)
    transcripts = await _collect(stream)

    assert [t.text for t in transcripts] == ["mera order", "mera order kab aayega?"]
    partial, final = transcripts
    assert not partial.is_final and not partial.endpoint
    assert final.is_final and final.endpoint
    assert final.language == "hi-IN" and final.provider == "sarvam"

    query = fake.stt_queries[0]
    assert query["model"] == "saaras:v4"
    assert query["language_code"] == "auto"
    assert query["mode"] == "codemix"
    assert query["sample_rate"] == "16000" and query["encoding"] == "linear16"
    assert fake.stt_headers[0]["Api-Subscription-Key"] == KEY

    await stream.stop_stream()
    await provider.aclose()
    assert fake.stt_events[-1] == "end"


@pytest.mark.asyncio
async def test_stt_pins_the_language_when_not_detecting(fake):
    provider = stt_mod.SarvamSTT(credential=KEY)
    stream = await provider.start_stream(language="ta-IN", detect_language=False)
    assert fake.stt_queries[0]["language_code"] == "ta-IN"
    await stream.stop_stream()
    await provider.aclose()


@pytest.mark.asyncio
async def test_stt_splits_large_audio_into_sarvam_sized_frames(fake):
    provider = stt_mod.SarvamSTT(credential=KEY)
    stream = await provider.start_stream(language="hi-IN")
    audio = bytes(range(256)) * 160  # 40,960 bytes
    await stream.push_audio(audio)
    await stream.stop_stream()
    await provider.aclose()

    assert all(len(frame) <= 16_000 for frame in fake.stt_audio)
    assert b"".join(fake.stt_audio) == audio


@pytest.mark.asyncio
async def test_stt_rejected_session_fails_at_open_so_the_chain_can_fail_over(fake):
    """A bad key is reported after the handshake; it must still fail the open."""
    fake.stt_on_connect = [
        {
            "event": "error",
            "code": "invalid_subscription_key",
            "is_fatal": True,
            "message": "bad key",
            "status_code": 401,
        }
    ]
    provider = stt_mod.SarvamSTT(credential="wrong")
    with pytest.raises(ProviderAuthError):
        await provider.start_stream(language="hi-IN")
    await provider.aclose()


@pytest.mark.asyncio
async def test_stt_refuses_a_language_saaras_does_not_hear(fake):
    provider = stt_mod.SarvamSTT(credential=KEY)
    with pytest.raises(ProviderBadRequest):
        await provider.start_stream(language="ar-SA", detect_language=False)
    assert fake.stt_queries == [], "must not connect for a language it cannot transcribe"
    await provider.aclose()


@pytest.mark.asyncio
async def test_stt_fatal_error_mid_call_is_raised_from_iteration(fake):
    """The session reopens STT on the next provider only if iteration raises."""
    fake.stt_on_audio = [
        {"event": "error", "code": "internal_error", "is_fatal": True, "message": "boom"}
    ]
    provider = stt_mod.SarvamSTT(credential=KEY)
    stream = await provider.start_stream(language="hi-IN")
    await stream.push_audio(b"\x00\x00" * 160)

    with pytest.raises(ProviderError):
        await _collect(stream, until_final=False)
    await stream.stop_stream()
    await provider.aclose()


@pytest.mark.asyncio
async def test_stt_non_fatal_error_keeps_the_stream_alive(fake):
    fake.stt_on_audio = [
        {"event": "error", "code": "chunk_too_large", "is_fatal": False, "message": "big"},
        {"event": "transcript.final", "utterance_idx": 0, "text": "theek hai"},
    ]
    provider = stt_mod.SarvamSTT(credential=KEY)
    stream = await provider.start_stream(language="hi-IN")
    await stream.push_audio(b"\x00\x00" * 160)
    transcripts = await _collect(stream)
    assert transcripts[-1].text == "theek hai"
    await stream.stop_stream()
    await provider.aclose()


# --------------------------------------------------------------------------- #
#  TTS
# --------------------------------------------------------------------------- #


def _configs(fake: FakeSarvam) -> list[dict[str, Any]]:
    return [m["data"] for m in fake.tts_messages if m["type"] == "config"]


@pytest.mark.asyncio
async def test_tts_sends_config_text_flush_and_streams_pcm(fake):
    provider = tts_mod.SarvamTTS(credential=KEY)
    chunks = [
        c async for c in provider.stream(
            "नमस्ते, आपकी क्या मदद कर सकती हूँ?",
            voice=VoiceSettings(sample_rate=16_000),
            language="hi-IN",
        )
    ]
    await provider.aclose()

    assert [m["type"] for m in fake.tts_messages] == ["config", "text", "flush"]
    config = _configs(fake)[0]
    assert config["language_code"] == "hi-IN"
    assert config["speaker"] == "ritu_hi_customer"
    assert config["output_audio_codec"] == "linear16"
    assert config["speech_sample_rate"] == "16000"

    audio = b"".join(c.data for c in chunks)
    assert audio == fake.tts_audio
    assert chunks[-1].is_final and chunks[-1].data == b""
    assert chunks[0].fmt.sample_rate == 16_000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("language", "expected"),
    [
        ("or-IN", "od-IN"),  # Odia is spelt differently on the TTS side
        ("as-IN", "hi-IN"),  # heard, not spoken: answered in Hindi
        ("ta-IN", "ta-IN"),
        ("en-US", "en-IN"),  # an English agent keeps an English voice
        ("ja-JP", "hi-IN"),
    ],
)
async def test_tts_language_codes(fake, language, expected):
    assert tts_mod.sarvam_tts_code(language) == expected


@pytest.mark.asyncio
async def test_tts_strips_a_wav_header_if_one_arrives(fake):
    fake.tts_wrap_wav = True
    provider = tts_mod.SarvamTTS(credential=KEY)
    chunk = await provider.synthesize("hello", language="en-IN")
    await provider.aclose()
    assert chunk.data == fake.tts_audio
    assert not chunk.data.startswith(b"RIFF")


@pytest.mark.asyncio
async def test_tts_reuses_a_socket_and_only_resends_config_on_change(fake):
    fake.tts_final_on_reconfig = True
    provider = tts_mod.SarvamTTS(credential=KEY)

    await provider.synthesize("pehla vaakya", language="hi-IN")
    await provider.synthesize("doosra vaakya", language="hi-IN")
    # The caller switched to Tamil: same socket, new config. The server's
    # `final` for the re-config must not be mistaken for this sentence's end.
    tamil = await provider.synthesize("வணக்கம்", language="ta-IN")
    await provider.aclose()

    assert fake.tts_connections == 1
    assert [c["language_code"] for c in _configs(fake)] == ["hi-IN", "ta-IN"]
    assert tamil.data == fake.tts_audio


@pytest.mark.asyncio
async def test_tts_error_event_maps_to_a_bad_request(fake):
    fake.tts_error = {"message": "speaker not valid for model", "code": 400}
    provider = tts_mod.SarvamTTS(credential=KEY)
    with pytest.raises(ProviderBadRequest):
        await provider.synthesize("hello", language="hi-IN")
    await provider.aclose()


@pytest.mark.asyncio
async def test_tts_abandoned_sentence_does_not_leak_into_the_next(fake):
    """Barge-in: the next sentence must not play the previous one's leftovers."""
    fake.tts_frame_delay = 0.05
    provider = tts_mod.SarvamTTS(credential=KEY, max_sockets=1)

    first = provider.stream("pehla lamba vaakya", language="hi-IN")
    await first.__anext__()
    await first.aclose()  # abandoned after one frame

    # Distinct audio for the second sentence, so leakage would be visible.
    fake.tts_audio = b"\x07\x00" * 800
    second = await asyncio.wait_for(provider.synthesize("doosra", language="hi-IN"), 5.0)
    await provider.aclose()

    assert second.data == fake.tts_audio
    assert fake.tts_connections == 1, "the drained socket should have been reused"


@pytest.mark.asyncio
async def test_tts_lists_v4_personas_per_language():
    provider = tts_mod.SarvamTTS(credential=KEY)
    tamil = await provider.list_voices("ta-IN")
    assert tamil and all("ta-IN" in v.languages for v in tamil)
    # No dedicated Malayalam persona: every persona is offered.
    assert len(await provider.list_voices("ml-IN")) == len(await provider.list_voices())
    # Assamese is spoken in Hindi, so Hindi voices are offered.
    assert all("hi-IN" in v.languages for v in await provider.list_voices("as-IN"))
    await provider.aclose()


# --------------------------------------------------------------------------- #
#  Registry
# --------------------------------------------------------------------------- #


def test_every_scheduled_language_is_registered():
    codes = set(languages.INDIAN_LANGUAGE_CODES)
    assert len(codes) == 23
    for code in codes:
        spec = languages.get(code)
        assert spec.code == code
        assert spec.preferred_stt[0] == "sarvam"


def test_languages_without_a_voice_are_spoken_in_hindi():
    spoken_by_sarvam = set(tts_mod._TTS_CODES)
    for code in languages.INDIAN_LANGUAGE_CODES:
        reply = languages.spoken_language(code)
        assert reply in spoken_by_sarvam, f"{code} would be answered in {reply}"
    assert languages.spoken_language("as-IN") == "hi-IN"
    assert languages.spoken_language("ta-IN") == "ta-IN"
    assert languages.spoken_language("fr-FR") == "fr-FR"
