"""ElevenLabs text-to-speech.

Default primary: the best multilingual quality of the set, and ``eleven_flash``
/ ``eleven_turbo`` are fast enough for conversation. Requests raw PCM directly
so no decoding sits between the vendor and the caller's ear.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import Any

from core.config import languages
from core.config.enums import Modality, TTSProviderId
from core.providers.base import (
    AudioChunk,
    AudioFormat,
    Pricing,
    ProviderBadRequest,
    ProviderError,
    ProviderInfo,
    TTSProvider,
    Voice,
    VoiceSettings,
)
from core.providers.http import HTTPClient, path_segment
from core.providers.registry import register

logger = logging.getLogger(__name__)

_BASE = "https://api.elevenlabs.io/v1"

#: ElevenLabs only serves PCM at these rates. Anything else must be resampled,
#: so we snap to the nearest supported rate and let the engine resample once.
_PCM_RATES = (16_000, 22_050, 24_000, 44_100)

_DEFAULT_VOICE = "21m00Tcm4TlvDq8ikWAM"  # "Rachel" - present on every account


def _nearest_rate(requested: int) -> int:
    return min(_PCM_RATES, key=lambda r: abs(r - requested))


@register
class ElevenLabsTTS(TTSProvider):
    info = ProviderInfo(
        id=TTSProviderId.ELEVENLABS,
        name="ElevenLabs",
        modality=Modality.TTS,
        credential_keys=("ELEVENLABS_API_KEY", "ELEVEN_API_KEY"),
        models=(
            "eleven_flash_v2_5",
            "eleven_turbo_v2_5",
            "eleven_multilingual_v2",
            "eleven_v3",
        ),
        supports_streaming=True,
        supports_voice_listing=True,
        pricing={
            "eleven_flash_v2_5": Pricing(per_1k_characters=0.03),
            "eleven_turbo_v2_5": Pricing(per_1k_characters=0.09),
            "default": Pricing(per_1k_characters=0.18),
        },
        docs_url="https://elevenlabs.io/docs/api-reference/text-to-speech",
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._http = HTTPClient(self.id, base_url=_BASE, total_timeout_s=60.0)

    def _headers(self) -> dict[str, str]:
        return {"xi-api-key": self.require_credential(), "Content-Type": "application/json"}

    def _payload(self, text: str, voice: VoiceSettings, language: str | None) -> dict[str, Any]:
        settings: dict[str, Any] = {
            "stability": voice.stability,
            "similarity_boost": voice.similarity,
            # ElevenLabs calls expressiveness "style"; above ~0.5 it noticeably
            # increases latency, which is why the default sits at 0.5.
            "style": voice.expressiveness,
            "use_speaker_boost": True,
        }
        # The v1 API rejects `speed` outside this window rather than clamping.
        if voice.speed != 1.0:
            settings["speed"] = max(0.7, min(1.2, voice.speed))

        payload: dict[str, Any] = {
            "text": text,
            "model_id": self.model or "eleven_flash_v2_5",
            "voice_settings": settings,
        }
        if language:
            payload["language_code"] = languages.get(language).code_for(self.id)
        return payload

    def _query(self, voice: VoiceSettings) -> str:
        rate = _nearest_rate(voice.sample_rate)
        # optimize_streaming_latency=3 trades a little prosody quality for a
        # materially lower time-to-first-byte - the right trade on a phone call.
        latency = self.options.get("latency_mode", 3)
        if str(latency) not in ("0", "1", "2", "3", "4"):
            raise ProviderBadRequest("latency_mode must be 0 to 4", provider=self.id)
        return f"?output_format=pcm_{rate}&optimize_streaming_latency={latency}"

    def _voice_id(self, voice: VoiceSettings) -> str:
        chosen = voice.voice_id or self.options.get("voice_id") or _DEFAULT_VOICE
        return path_segment(chosen, what="voice_id", provider=self.id)

    async def synthesize(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AudioChunk:
        voice = voice or VoiceSettings()
        voice_id = self._voice_id(voice)
        rate = _nearest_rate(voice.sample_rate)

        data = await self._http.post_bytes(
            f"/text-to-speech/{voice_id}{self._query(voice)}",
            self._payload(text, voice, language),
            headers=self._headers(),
        )
        return AudioChunk(
            data=data, fmt=AudioFormat(sample_rate=rate, encoding="pcm_s16le"), is_final=True
        )

    async def stream(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AsyncIterator[AudioChunk]:
        voice = voice or VoiceSettings()
        voice_id = self._voice_id(voice)
        fmt = AudioFormat(sample_rate=_nearest_rate(voice.sample_rate), encoding="pcm_s16le")

        async for chunk in self._http.stream_bytes(
            f"/text-to-speech/{voice_id}/stream{self._query(voice)}",
            self._payload(text, voice, language),
            headers=self._headers(),
        ):
            yield AudioChunk(data=chunk, fmt=fmt)
        yield AudioChunk(data=b"", fmt=fmt, is_final=True)

    async def list_voices(self, language: str | None = None) -> list[Voice]:
        try:
            data = await self._http.get_json("/voices", headers={"xi-api-key": self.require_credential()})
        except ProviderError as exc:
            logger.warning("elevenlabs voice listing failed: %s", exc)
            return []

        out: list[Voice] = []
        for v in data.get("voices", []):
            labels = v.get("labels") or {}
            out.append(
                Voice(
                    id=v.get("voice_id", ""),
                    name=v.get("name", ""),
                    provider=self.id,
                    gender=labels.get("gender"),
                    accent=labels.get("accent"),
                    description=v.get("description") or labels.get("description") or "",
                    preview_url=v.get("preview_url"),
                    languages=tuple(
                        lang.get("language_id", "")
                        for lang in (v.get("verified_languages") or [])
                    ),
                )
            )
        return out

    async def health_check(self) -> bool:
        if not self.credential:
            return False
        try:
            await self._http.get_json("/user/subscription", headers={"xi-api-key": self.credential})
            return True
        except ProviderError:
            return False

    async def aclose(self) -> None:
        await self._http.aclose()
        await super().aclose()
