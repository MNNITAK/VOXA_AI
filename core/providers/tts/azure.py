"""Azure AI text-to-speech.

Speaks SSML, which is what lets the normalised speed/expressiveness sliders map
onto real prosody control. Azure's Mandarin and Cantonese neural voices are the
best available for the China market, so this is the recommended primary for
``zh-*`` agents.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from typing import Any
from xml.sax.saxutils import escape, quoteattr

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

#: Azure names its PCM formats rather than parameterising them.
_OUTPUT_FORMATS = {
    8_000: "raw-8khz-16bit-mono-pcm",
    16_000: "raw-16khz-16bit-mono-pcm",
    24_000: "raw-24khz-16bit-mono-pcm",
    48_000: "raw-48khz-16bit-mono-pcm",
}

#: Sensible default voice per locale so an operator who picks "Mandarin" gets a
#: working voice without hunting through the catalogue.
_DEFAULT_VOICES = {
    "zh-CN": "zh-CN-XiaoxiaoNeural",
    "zh-TW": "zh-TW-HsiaoChenNeural",
    "yue-HK": "zh-HK-HiuMaanNeural",
    "ar-SA": "ar-SA-ZariyahNeural",
    "ar-AE": "ar-AE-FatimaNeural",
    "ja-JP": "ja-JP-NanamiNeural",
    "ko-KR": "ko-KR-SunHiNeural",
    "th-TH": "th-TH-PremwadeeNeural",
    "vi-VN": "vi-VN-HoaiMyNeural",
    "en-US": "en-US-AvaNeural",
}


@register
class AzureTTS(TTSProvider):
    info = ProviderInfo(
        id=TTSProviderId.AZURE,
        name="Azure Speech TTS",
        modality=Modality.TTS,
        credential_keys=("AZURE_SPEECH_KEY",),
        models=("neural",),
        supports_streaming=True,
        supports_voice_listing=True,
        pricing={"default": Pricing(per_1k_characters=0.016)},
        docs_url="https://learn.microsoft.com/azure/ai-services/speech-service/rest-text-to-speech",
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.region = kwargs.get("region") or "eastasia"
        self._http = HTTPClient(
            self.id, base_url=f"https://{self.region}.tts.speech.microsoft.com", total_timeout_s=60.0
        )

    def _resolve_voice(self, voice: VoiceSettings, language: str | None) -> tuple[str, str]:
        locale = languages.get(language).code_for(self.id)
        name = voice.voice_id or self.options.get("voice_id") or _DEFAULT_VOICES.get(locale)
        if not name:
            name = _DEFAULT_VOICES["en-US"]
        return locale, name

    def _ssml(self, text: str, voice: VoiceSettings, language: str | None) -> str:
        locale, name = self._resolve_voice(voice, language)

        # Azure wants a percentage delta, not a multiplier.
        rate_pct = int(round((voice.speed - 1.0) * 100))
        rate = f"{rate_pct:+d}%"

        body = escape(text)
        # mstts:express-as needs the higher expressiveness settings to be worth
        # the extra markup; below that the plain voice sounds more natural.
        if voice.expressiveness >= 0.65:
            style = self.options.get("style", "friendly")
            degree = round(0.5 + voice.expressiveness, 2)
            body = (
                f'<mstts:express-as style={quoteattr(str(style))} styledegree="{degree}">{body}</mstts:express-as>'
            )

        return (
            '<speak version="1.0" xmlns="http://www.w3.org/2001/10/Synthesis" '
            'xmlns:mstts="http://www.w3.org/2001/mstts" '
            f'xml:lang="{locale}">'
            f'<voice name={quoteattr(name)}>'
            f'<prosody rate="{rate}">{body}</prosody>'
            "</voice></speak>"
        )

    def _headers(self, voice: VoiceSettings) -> dict[str, str]:
        fmt = _OUTPUT_FORMATS.get(voice.sample_rate, _OUTPUT_FORMATS[24_000])
        return {
            "Ocp-Apim-Subscription-Key": self.require_credential(),
            "Content-Type": "application/ssml+xml",
            "X-Microsoft-OutputFormat": fmt,
            "User-Agent": "voice-os",
        }

    def _fmt(self, voice: VoiceSettings) -> AudioFormat:
        rate = voice.sample_rate if voice.sample_rate in _OUTPUT_FORMATS else 24_000
        return AudioFormat(sample_rate=rate, encoding="pcm_s16le")

    async def synthesize(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AudioChunk:
        voice = voice or VoiceSettings()
        data = await self._http.post_bytes(
            "/cognitiveservices/v1",
            data=self._ssml(text, voice, language).encode("utf-8"),
            headers=self._headers(voice),
        )
        return AudioChunk(data=data, fmt=self._fmt(voice), is_final=True)

    async def stream(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AsyncIterator[AudioChunk]:
        voice = voice or VoiceSettings()
        fmt = self._fmt(voice)

        async for chunk in self._http.stream_bytes(
            "/cognitiveservices/v1",
            data=self._ssml(text, voice, language).encode("utf-8"),
            headers=self._headers(voice),
        ):
            yield AudioChunk(data=chunk, fmt=fmt)
        yield AudioChunk(data=b"", fmt=fmt, is_final=True)

    async def list_voices(self, language: str | None = None) -> list[Voice]:
        try:
            payload = await self._http.get_json(
                "/cognitiveservices/voices/list",
                headers={"Ocp-Apim-Subscription-Key": self.require_credential()},
            )
        except ProviderError as exc:
            logger.warning("azure voice listing failed: %s", exc)
            return []

        items = payload.get("data", payload) if isinstance(payload, dict) else payload
        if not isinstance(items, list):
            return []

        wanted = languages.get(language).code_for(self.id) if language else None
        out: list[Voice] = []
        for v in items:
            locale = v.get("Locale", "")
            if wanted and locale != wanted:
                continue
            out.append(
                Voice(
                    id=v.get("ShortName", ""),
                    name=v.get("DisplayName") or v.get("LocalName") or v.get("ShortName", ""),
                    provider=self.id,
                    gender=(v.get("Gender") or "").lower() or None,
                    languages=(locale,),
                    description=", ".join(v.get("StyleList") or []),
                )
            )
        return out

    async def aclose(self) -> None:
        await self._http.aclose()
        await super().aclose()
