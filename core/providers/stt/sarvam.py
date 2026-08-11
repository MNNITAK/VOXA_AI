"""Sarvam AI speech-to-text.

Specialist for Indian languages and Indian-accented English. Carried over from
the original implementation, now behind the standard interface so it can sit in
a failover chain like anything else.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import aiohttp

from core.config import languages
from core.config.enums import Modality, STTProviderId
from core.providers.base import (
    ENGINE_FORMAT,
    AudioFormat,
    Pricing,
    ProviderInfo,
    STTProvider,
    STTStream,
    Transcript,
)
from core.providers.http import HTTPClient
from core.providers.registry import register
from core.providers.stt.buffered import BufferedSTTStream
from core.providers.stt.openai import pcm_to_wav

logger = logging.getLogger(__name__)


@register
class SarvamSTT(STTProvider):
    info = ProviderInfo(
        id=STTProviderId.SARVAM,
        name="Sarvam AI",
        modality=Modality.STT,
        credential_keys=("SARVAM_API_KEY",),
        models=("saarika:v2", "saarika:v1"),
        supports_streaming=False,
        supports_realtime=False,
        supports_language_detection=True,
        pricing={"default": Pricing(per_audio_minute=0.003)},
        docs_url="https://docs.sarvam.ai/api-reference-docs/speech-to-text",
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._http = HTTPClient(self.id, base_url="https://api.sarvam.ai", total_timeout_s=30.0)

    async def start_stream(
        self,
        *,
        language: str | None = None,
        sample_rate: int = 16_000,
        detect_language: bool = False,
        candidates: list[str] | None = None,
    ) -> STTStream:
        fmt = AudioFormat(sample_rate=sample_rate)

        async def _transcribe(audio: bytes, audio_fmt: AudioFormat) -> Transcript:
            return await self.transcribe(
                audio, fmt=audio_fmt, language=language, detect_language=detect_language
            )

        return BufferedSTTStream(_transcribe, fmt, self.id)

    async def transcribe(
        self,
        audio: bytes,
        *,
        fmt: AudioFormat = ENGINE_FORMAT,
        language: str | None = None,
        detect_language: bool = False,
    ) -> Transcript:
        key = self.require_credential()

        form = aiohttp.FormData()
        form.add_field("file", pcm_to_wav(audio, fmt), filename="audio.wav", content_type="audio/wav")
        form.add_field("model", self.model or "saarika:v2")
        # "unknown" is Sarvam's explicit auto-detect sentinel.
        form.add_field(
            "language_code",
            "unknown" if detect_language else languages.get(language).code_for(self.id),
        )

        raw = await self._http.post_bytes(
            "/speech-to-text", data=form, headers={"api-subscription-key": key}
        )
        payload = json.loads(raw or b"{}")

        return Transcript(
            text=(payload.get("transcript") or "").strip(),
            is_final=True,
            confidence=1.0,
            language=payload.get("language_code"),
            provider=self.id,
            endpoint=True,
            end_ms=fmt.duration_ms(len(audio)),
        )

    async def aclose(self) -> None:
        await self._http.aclose()
        await super().aclose()
