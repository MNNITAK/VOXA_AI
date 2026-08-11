"""OpenAI text-to-speech.

Requests ``response_format=pcm``, which OpenAI returns as 24 kHz 16-bit mono -
already the engine's native shape, so this is the cheapest fallback to decode.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import Any

from core.config.enums import Modality, TTSProviderId
from core.providers.base import (
    AudioChunk,
    AudioFormat,
    Pricing,
    ProviderInfo,
    TTSProvider,
    Voice,
    VoiceSettings,
)
from core.providers.http import HTTPClient
from core.providers.registry import register

logger = logging.getLogger(__name__)

#: OpenAI's PCM output is fixed at 24 kHz regardless of what we ask for.
_NATIVE_RATE = 24_000

_VOICES = (
    ("alloy", "neutral"), ("ash", "male"), ("ballad", "male"), ("coral", "female"),
    ("echo", "male"), ("fable", "neutral"), ("onyx", "male"), ("nova", "female"),
    ("sage", "female"), ("shimmer", "female"),
)


@register
class OpenAITTS(TTSProvider):
    info = ProviderInfo(
        id=TTSProviderId.OPENAI,
        name="OpenAI TTS",
        modality=Modality.TTS,
        credential_keys=("OPENAI_API_KEY",),
        models=("gpt-4o-mini-tts", "tts-1", "tts-1-hd"),
        supports_streaming=True,
        supports_voice_listing=True,
        pricing={
            "tts-1": Pricing(per_1k_characters=0.015),
            "tts-1-hd": Pricing(per_1k_characters=0.030),
            "gpt-4o-mini-tts": Pricing(per_1k_characters=0.012),
            "default": Pricing(per_1k_characters=0.015),
        },
        docs_url="https://platform.openai.com/docs/guides/text-to-speech",
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._http = HTTPClient(
            self.id,
            base_url=kwargs.get("base_url") or "https://api.openai.com/v1",
            total_timeout_s=60.0,
        )

    def _payload(self, text: str, voice: VoiceSettings) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model or "tts-1",
            "input": text,
            "voice": voice.voice_id or self.options.get("voice_id") or "alloy",
            "response_format": "pcm",
            "speed": max(0.25, min(4.0, voice.speed)),
        }
        # Only the gpt-4o audio models accept a style instruction.
        if (self.model or "").startswith("gpt-4o") and (hint := self.options.get("instructions")):
            payload["instructions"] = hint
        return payload

    async def synthesize(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AudioChunk:
        voice = voice or VoiceSettings()
        data = await self._http.post_bytes(
            "/audio/speech",
            self._payload(text, voice),
            headers={"Authorization": f"Bearer {self.require_credential()}"},
        )
        return AudioChunk(
            data=data, fmt=AudioFormat(sample_rate=_NATIVE_RATE, encoding="pcm_s16le"), is_final=True
        )

    async def stream(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AsyncIterator[AudioChunk]:
        voice = voice or VoiceSettings()
        fmt = AudioFormat(sample_rate=_NATIVE_RATE, encoding="pcm_s16le")

        async for chunk in self._http.stream_bytes(
            "/audio/speech",
            self._payload(text, voice),
            headers={"Authorization": f"Bearer {self.require_credential()}"},
        ):
            yield AudioChunk(data=chunk, fmt=fmt)
        yield AudioChunk(data=b"", fmt=fmt, is_final=True)

    async def list_voices(self, language: str | None = None) -> list[Voice]:
        # Fixed catalogue - OpenAI has no listing endpoint.
        return [
            Voice(id=vid, name=vid.title(), provider=self.id, gender=gender, description="OpenAI preset voice")
            for vid, gender in _VOICES
        ]

    async def aclose(self) -> None:
        await self._http.aclose()
        await super().aclose()
