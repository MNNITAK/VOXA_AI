"""Cartesia Sonic text-to-speech.

The lowest-latency option in the set, which makes it a strong first fallback:
if ElevenLabs degrades, the caller hears a different voice but no extra delay.
"""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from core.config import languages
from core.config.enums import Modality, TTSProviderId
from core.providers.base import (
    AudioChunk,
    AudioFormat,
    Pricing,
    ProviderError,
    ProviderInfo,
    TTSProvider,
    Voice,
    VoiceSettings,
)
from core.providers.http import HTTPClient
from core.providers.registry import register

logger = logging.getLogger(__name__)

_BASE = "https://api.cartesia.ai"
_API_VERSION = "2024-11-13"
_DEFAULT_VOICE = "f786b574-daa5-4673-aa0c-cbe3e8534c02"


@register
class CartesiaTTS(TTSProvider):
    info = ProviderInfo(
        id=TTSProviderId.CARTESIA,
        name="Cartesia",
        modality=Modality.TTS,
        credential_keys=("CARTESIA_API_KEY",),
        models=("sonic-2", "sonic-turbo", "sonic-english", "sonic-multilingual"),
        supports_streaming=True,
        supports_voice_listing=True,
        pricing={"default": Pricing(per_1k_characters=0.028)},
        docs_url="https://docs.cartesia.ai/api-reference/tts/bytes",
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._http = HTTPClient(self.id, base_url=_BASE, total_timeout_s=60.0)

    def _headers(self) -> dict[str, str]:
        return {
            "X-API-Key": self.require_credential(),
            "Cartesia-Version": _API_VERSION,
            "Content-Type": "application/json",
        }

    def _payload(self, text: str, voice: VoiceSettings, language: str | None) -> dict[str, Any]:
        controls: dict[str, Any] = {}
        # Cartesia takes named speed/emotion levels rather than a float, so the
        # normalised slider is bucketed onto its vocabulary.
        if voice.speed <= 0.85:
            controls["speed"] = "slow"
        elif voice.speed >= 1.15:
            controls["speed"] = "fast"
        else:
            controls["speed"] = "normal"

        if voice.expressiveness >= 0.7:
            controls["emotion"] = ["positivity:high"]
        elif voice.expressiveness <= 0.3:
            controls["emotion"] = ["positivity:low"]

        return {
            "model_id": self.model or "sonic-2",
            "transcript": text,
            "voice": {
                "mode": "id",
                "id": voice.voice_id or self.options.get("voice_id") or _DEFAULT_VOICE,
                "__experimental_controls": controls,
            },
            "language": languages.get(language).base if language else "en",
            "output_format": {
                "container": "raw",
                "encoding": "pcm_s16le",
                "sample_rate": voice.sample_rate,
            },
        }

    async def synthesize(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AudioChunk:
        voice = voice or VoiceSettings()
        data = await self._http.post_bytes(
            "/tts/bytes", self._payload(text, voice, language), headers=self._headers()
        )
        return AudioChunk(
            data=data,
            fmt=AudioFormat(sample_rate=voice.sample_rate, encoding="pcm_s16le"),
            is_final=True,
        )

    async def stream(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AsyncIterator[AudioChunk]:
        voice = voice or VoiceSettings()
        fmt = AudioFormat(sample_rate=voice.sample_rate, encoding="pcm_s16le")

        async for event in self._http.stream_sse(
            "/tts/sse", self._payload(text, voice, language), headers=self._headers()
        ):
            try:
                payload = json.loads(event)
            except json.JSONDecodeError:
                continue

            kind = payload.get("type")
            if kind == "chunk" and payload.get("data"):
                yield AudioChunk(data=base64.b64decode(payload["data"]), fmt=fmt)
            elif kind == "error":
                raise ProviderError(payload.get("error", "cartesia stream error"), provider=self.id)
            elif kind == "done":
                break

        yield AudioChunk(data=b"", fmt=fmt, is_final=True)

    async def list_voices(self, language: str | None = None) -> list[Voice]:
        try:
            data = await self._http.get_json("/voices", headers=self._headers())
        except ProviderError as exc:
            logger.warning("cartesia voice listing failed: %s", exc)
            return []

        items = data.get("data") if isinstance(data.get("data"), list) else data.get("voices", [])
        return [
            Voice(
                id=v.get("id", ""),
                name=v.get("name", ""),
                provider=self.id,
                description=v.get("description", ""),
                languages=(v.get("language", "en"),),
            )
            for v in (items or [])
        ]

    async def aclose(self) -> None:
        await self._http.aclose()
        await super().aclose()
