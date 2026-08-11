"""OpenAI speech-to-text (Whisper / gpt-4o-transcribe).

Batch-only, so it runs behind :class:`BufferedSTTStream`. Its value in a chain
is breadth: Whisper handles ~100 languages, which makes it a sensible universal
fallback when a language-specialised primary is unavailable.
"""

from __future__ import annotations

import io
import logging
import wave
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

logger = logging.getLogger(__name__)


def pcm_to_wav(pcm: bytes, fmt: AudioFormat) -> bytes:
    """Wrap raw PCM in a WAV container.

    Whisper's endpoint infers format from the file, and raw PCM has no header to
    infer from - without this it either rejects the upload or decodes it at the
    wrong sample rate and returns confident nonsense.
    """
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(fmt.channels)
        wav.setsampwidth(2)
        wav.setframerate(fmt.sample_rate)
        wav.writeframes(pcm)
    return buf.getvalue()


@register
class OpenAISTT(STTProvider):
    info = ProviderInfo(
        id=STTProviderId.OPENAI,
        name="OpenAI Speech-to-Text",
        modality=Modality.STT,
        credential_keys=("OPENAI_API_KEY",),
        models=("gpt-4o-transcribe", "gpt-4o-mini-transcribe", "whisper-1"),
        supports_streaming=False,
        supports_realtime=False,
        supports_language_detection=True,
        pricing={
            "whisper-1": Pricing(per_audio_minute=0.006),
            "gpt-4o-transcribe": Pricing(per_audio_minute=0.006),
            "gpt-4o-mini-transcribe": Pricing(per_audio_minute=0.003),
            "default": Pricing(per_audio_minute=0.006),
        },
        docs_url="https://platform.openai.com/docs/guides/speech-to-text",
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._http = HTTPClient(
            self.id,
            base_url=kwargs.get("base_url") or "https://api.openai.com/v1",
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

        form = aiohttp.FormData()
        form.add_field("file", pcm_to_wav(audio, fmt), filename="audio.wav", content_type="audio/wav")
        form.add_field("model", self.model or "whisper-1")
        form.add_field("response_format", "json")
        if language and not detect_language:
            # Whisper wants a bare ISO-639-1 code, not a full locale.
            form.add_field("language", languages.get(language).base)

        data = await self._http.post_bytes(
            "/audio/transcriptions", data=form, headers={"Authorization": f"Bearer {key}"}
        )

        import json

        parsed = json.loads(data or b"{}")
        return Transcript(
            text=(parsed.get("text") or "").strip(),
            is_final=True,
            confidence=1.0,  # Whisper does not return a confidence score.
            language=parsed.get("language"),
            provider=self.id,
            endpoint=True,
            end_ms=fmt.duration_ms(len(audio)),
        )

    async def aclose(self) -> None:
        await self._http.aclose()
        await super().aclose()
