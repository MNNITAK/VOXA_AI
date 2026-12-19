"""Azure AI Speech-to-Text.

Azure is the strongest option in this chain for Mandarin, Cantonese and Arabic,
which matters directly for an agency selling into those markets. Configured with
``region`` (default ``eastasia``) via the provider options.
"""

from __future__ import annotations

import json
import logging
from typing import Any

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
from core.providers.http import HTTPClient, path_segment
from core.providers.registry import register
from core.providers.stt.buffered import BufferedSTTStream
from core.providers.stt.openai import pcm_to_wav

logger = logging.getLogger(__name__)


@register
class AzureSTT(STTProvider):
    info = ProviderInfo(
        id=STTProviderId.AZURE,
        name="Azure Speech",
        modality=Modality.STT,
        credential_keys=("AZURE_SPEECH_KEY",),
        models=("conversation", "interactive", "dictation"),
        supports_streaming=False,
        supports_realtime=False,
        supports_language_detection=True,
        pricing={"default": Pricing(per_audio_minute=0.0167)},
        docs_url="https://learn.microsoft.com/azure/ai-services/speech-service/rest-speech-to-text",
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.region = kwargs.get("region") or "eastasia"
        self._http = HTTPClient(
            self.id,
            base_url=f"https://{self.region}.stt.speech.microsoft.com",
            total_timeout_s=30.0,
        )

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
        lang = languages.get(language).code_for(self.id)
        mode = path_segment(self.model or "conversation", what="model", provider=self.id)

        path = (
            f"/speech/recognition/{mode}/cognitiveservices/v1"
            f"?language={lang}&format=detailed&profanity=raw"
        )
        raw = await self._http.post_bytes(
            path,
            data=pcm_to_wav(audio, fmt),
            headers={
                "Ocp-Apim-Subscription-Key": key,
                "Content-Type": f"audio/wav; codecs=audio/pcm; samplerate={fmt.sample_rate}",
                "Accept": "application/json",
            },
        )

        payload = json.loads(raw or b"{}")
        if payload.get("RecognitionStatus") != "Success":
            # NoMatch means silence, not an error - return an empty transcript
            # so the engine treats it as "caller said nothing".
            return Transcript(text="", is_final=True, provider=self.id, endpoint=True)

        best = (payload.get("NBest") or [{}])[0]
        return Transcript(
            text=(best.get("Display") or payload.get("DisplayText") or "").strip(),
            is_final=True,
            confidence=float(best.get("Confidence", 1.0)),
            language=lang,
            provider=self.id,
            endpoint=True,
            end_ms=fmt.duration_ms(len(audio)),
        )

    async def aclose(self) -> None:
        await self._http.aclose()
        await super().aclose()
