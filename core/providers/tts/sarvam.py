"""Sarvam AI text-to-speech (Bulbul).

Indian-language specialist. Returns base64 WAV rather than raw PCM, so the
adapter strips the RIFF header to hand the engine bare PCM like every other
provider.
"""

from __future__ import annotations

import base64
import io
import logging
import wave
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

#: Sarvam only accepts these output rates.
_RATES = (8_000, 16_000, 22_050)

_SPEAKERS = (
    ("anushka", "Anushka", "female"), ("manisha", "Manisha", "female"),
    ("vidya", "Vidya", "female"), ("arya", "Arya", "female"),
    ("abhilash", "Abhilash", "male"), ("karun", "Karun", "male"),
    ("hitesh", "Hitesh", "male"),
)


def wav_to_pcm(payload: bytes) -> tuple[bytes, int]:
    """Strip the WAV container, returning ``(pcm, sample_rate)``.

    Passing a RIFF header straight to the media transport produces an audible
    click at the start of every utterance, so it has to come off here.
    """
    try:
        with wave.open(io.BytesIO(payload), "rb") as wav:
            return wav.readframes(wav.getnframes()), wav.getframerate()
    except (wave.Error, EOFError):
        # Not actually a WAV - assume it is already bare PCM.
        return payload, 22_050


@register
class SarvamTTS(TTSProvider):
    info = ProviderInfo(
        id=TTSProviderId.SARVAM,
        name="Sarvam AI TTS",
        modality=Modality.TTS,
        credential_keys=("SARVAM_API_KEY",),
        models=("bulbul:v2", "bulbul:v1"),
        supports_streaming=False,
        supports_voice_listing=True,
        pricing={"default": Pricing(per_1k_characters=0.020)},
        docs_url="https://docs.sarvam.ai/api-reference-docs/text-to-speech",
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._http = HTTPClient(self.id, base_url="https://api.sarvam.ai", total_timeout_s=60.0)

    async def synthesize(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AudioChunk:
        voice = voice or VoiceSettings()
        rate = min(_RATES, key=lambda r: abs(r - voice.sample_rate))

        payload = {
            "inputs": [text],
            "target_language_code": languages.get(language or "hi-IN").code_for(self.id),
            "speaker": voice.voice_id or self.options.get("voice_id") or "anushka",
            "model": self.model or "bulbul:v2",
            "speech_sample_rate": rate,
            # Sarvam's pace is a multiplier like ours, bounded to [0.3, 3.0].
            "pace": max(0.3, min(3.0, voice.speed)),
            # Map expressiveness onto pitch variation, its nearest analogue.
            "pitch": round((voice.expressiveness - 0.5) * 0.5, 3),
            "loudness": 1.0,
            "enable_preprocessing": True,
        }

        response = await self._http.post_json(
            "/text-to-speech", payload, headers={"api-subscription-key": self.require_credential()}
        )
        audios = response.get("audios") or []
        if not audios:
            raise ProviderError("no audio returned", provider=self.id)

        pcm, actual_rate = wav_to_pcm(base64.b64decode(audios[0]))
        return AudioChunk(
            data=pcm, fmt=AudioFormat(sample_rate=actual_rate, encoding="pcm_s16le"), is_final=True
        )

    async def stream(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AsyncIterator[AudioChunk]:
        """No streaming API - emit the whole clip as one chunk.

        Correct, just higher latency, which is why Sarvam belongs in a fallback
        slot rather than as primary for a latency-sensitive agent.
        """
        chunk = await self.synthesize(text, voice=voice, language=language)
        yield chunk

    async def list_voices(self, language: str | None = None) -> list[Voice]:
        indian = tuple(spec.code for spec in languages.LANGUAGES if spec.code.endswith("-IN"))
        return [
            Voice(id=sid, name=name, provider=self.id, gender=gender, languages=indian)
            for sid, name, gender in _SPEAKERS
        ]

    async def aclose(self) -> None:
        await self._http.aclose()
        await super().aclose()
