"""Google Cloud Speech-to-Text.

Uses the synchronous ``speech:recognize`` endpoint behind the buffered shim.
Google's value in a chain is coverage of languages the others handle poorly -
Cantonese (``yue-Hant-HK``) in particular.
"""

from __future__ import annotations

import base64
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
    Word,
)
from core.providers.http import HTTPClient
from core.providers.registry import register
from core.providers.stt.buffered import BufferedSTTStream

logger = logging.getLogger(__name__)


@register
class GoogleSTT(STTProvider):
    info = ProviderInfo(
        id=STTProviderId.GOOGLE,
        name="Google Speech-to-Text",
        modality=Modality.STT,
        credential_keys=("GOOGLE_SPEECH_API_KEY", "GOOGLE_API_KEY"),
        models=("latest_long", "latest_short", "telephony", "command_and_search"),
        supports_streaming=False,
        supports_realtime=False,
        supports_language_detection=True,
        pricing={"default": Pricing(per_audio_minute=0.016)},
        docs_url="https://cloud.google.com/speech-to-text/docs/reference/rest",
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._http = HTTPClient(
            self.id, base_url="https://speech.googleapis.com/v1", total_timeout_s=30.0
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
                audio,
                fmt=audio_fmt,
                language=language,
                detect_language=detect_language,
                candidates=candidates,
            )

        return BufferedSTTStream(_transcribe, fmt, self.id)

    async def transcribe(
        self,
        audio: bytes,
        *,
        fmt: AudioFormat = ENGINE_FORMAT,
        language: str | None = None,
        detect_language: bool = False,
        candidates: list[str] | None = None,
    ) -> Transcript:
        key = self.require_credential()
        primary = languages.get(language).code_for(self.id)

        config: dict[str, Any] = {
            "encoding": "LINEAR16",
            "sampleRateHertz": fmt.sample_rate,
            "languageCode": primary,
            "enableAutomaticPunctuation": True,
            "enableWordConfidence": True,
            "model": self.model or "telephony",
        }
        # Google does language *detection* by being handed alternatives rather
        # than a detect flag; without candidates it just uses languageCode.
        if detect_language and candidates:
            config["alternativeLanguageCodes"] = [
                languages.get(c).code_for(self.id) for c in candidates if languages.get(c).code_for(self.id) != primary
            ][:3]  # API caps alternatives at 3

        response = await self._http.post_json(
            f"/speech:recognize?key={key}",
            {"config": config, "audio": {"content": base64.b64encode(audio).decode("ascii")}},
        )

        results = response.get("results") or []
        if not results:
            return Transcript(text="", is_final=True, provider=self.id, endpoint=True)

        alt = (results[0].get("alternatives") or [{}])[0]
        words = [
            Word(
                text=w.get("word", ""),
                start_ms=_secs(w.get("startTime")) * 1000,
                end_ms=_secs(w.get("endTime")) * 1000,
                confidence=float(w.get("confidence", 1.0)),
            )
            for w in (alt.get("words") or [])
        ]
        return Transcript(
            text=(alt.get("transcript") or "").strip(),
            is_final=True,
            confidence=float(alt.get("confidence", 1.0)),
            language=results[0].get("languageCode"),
            words=words,
            provider=self.id,
            endpoint=True,
        )

    async def aclose(self) -> None:
        await self._http.aclose()
        await super().aclose()


def _secs(value: Any) -> float:
    """Parse Google's ``"1.400s"`` duration strings."""
    if not value:
        return 0.0
    try:
        return float(str(value).rstrip("s"))
    except ValueError:
        return 0.0
