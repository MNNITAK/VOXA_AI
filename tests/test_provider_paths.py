"""Text a user types cannot choose which vendor endpoint receives our API key."""

from __future__ import annotations

import pytest

from core.providers.base import ENGINE_FORMAT, Message, ProviderBadRequest, VoiceSettings
from core.providers.http import path_segment
from core.providers.llm.gemini import GeminiLLM
from core.providers.stt.azure import AzureSTT
from core.providers.tts.azure import AzureTTS
from core.providers.tts.elevenlabs import ElevenLabsTTS

HOSTILE = ["../../v1/user", "x/../../user", "x?y=1", "x#", "x%2f..", "..", ".", "x y", "x\n", "é", "a" * 129]


class Recorder:
    """Stands in for ``HTTPClient`` and remembers the paths it was given."""

    def __init__(self) -> None:
        self.paths: list[str] = []

    async def post_json(self, path, *_, **__):
        self.paths.append(path)
        return {}

    async def post_bytes(self, path, *_, **__):
        self.paths.append(path)
        return b"{}"

    async def stream_bytes(self, path, *_, **__):
        self.paths.append(path)
        yield b""

    async def stream_sse(self, path, *_, **__):
        self.paths.append(path)
        for nothing in ():
            yield nothing


def _adapter(cls, **kwargs):
    adapter = cls(credential="secret", **kwargs)
    adapter._http = Recorder()
    return adapter


async def _drain(stream) -> None:
    async for _ in stream:
        pass


async def _gemini(value):
    for call in ("generate", "stream"):
        llm = _adapter(GeminiLLM, model=value)
        message = [Message(role="user", content="hi")]
        yield llm._http, llm.generate(message) if call == "generate" else _drain(llm.stream(message))


async def _elevenlabs(value):
    for how in ("voice", "option"):
        for call in ("synthesize", "stream"):
            tts = _adapter(ElevenLabsTTS, **({"voice_id": value} if how == "option" else {}))
            voice = VoiceSettings(voice_id=value) if how == "voice" else None
            if call == "synthesize":
                yield tts._http, tts.synthesize("hi", voice=voice)
            else:
                yield tts._http, _drain(tts.stream("hi", voice=voice))


async def _azure(value):
    stt = _adapter(AzureSTT, model=value)
    yield stt._http, stt.transcribe(b"\0" * 320, fmt=ENGINE_FORMAT)


@pytest.mark.parametrize("requests", [_gemini, _elevenlabs, _azure])
async def test_only_a_plain_id_reaches_the_path(requests):
    for value in HOSTILE:
        async for http, request in requests(value):
            with pytest.raises(ProviderBadRequest):
                await request
            assert http.paths == []
    async for http, request in requests("gemini-2.5-flash_01"):
        await request
        assert "/gemini-2.5-flash_01" in http.paths[0]


async def test_elevenlabs_latency_mode_cannot_add_parameters():
    tts = _adapter(ElevenLabsTTS, latency_mode="3&x=1")
    with pytest.raises(ProviderBadRequest):
        await tts.synthesize("hi")


def test_azure_markup_cannot_be_broken_out_of():
    tts = _adapter(AzureTTS, style='x"><audio src="https://e.example"/>')
    voice = VoiceSettings(voice_id='v"><audio/>', expressiveness=1.0)
    assert "<audio" not in tts._ssml("hi", voice, None)


def test_path_segment_accepts_what_vendors_use():
    for value in ("21m00Tcm4TlvDq8ikWAM", "gemini-3.1-flash-lite", "conversation"):
        assert path_segment(value, what="id", provider="x") == value
