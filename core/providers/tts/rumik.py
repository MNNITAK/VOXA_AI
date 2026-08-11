"""Rumik.ai Silk text-to-speech.

Verified against the live API (docs.rumik.ai). Two models:

* ``muga`` — the expressive one. Delivery is steered by prefixing the text with
  a tone tag (``[happy]``) and inline events (``<laugh>``).
* ``mulberry`` — faster, and takes either a preset ``speaker`` or a
  natural-language ``description`` of the voice. **One of the two is required**
  for this model; sending neither is a 4xx.

The endpoint always returns a 24 kHz mono WAV. The engine wants bare PCM, so the
RIFF header is stripped here — leaving it on produces an audible click at the
start of every utterance.

Pricing is per minute of audio (~₹0.4/min in India, ~$0.005/min elsewhere)
rather than per character, which is why ``Pricing`` uses ``per_audio_minute``.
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
    ProviderError,
    ProviderInfo,
    TTSProvider,
    Voice,
    VoiceSettings,
)
from core.providers.http import HTTPClient
from core.providers.registry import register
from core.providers.tts.sarvam import wav_to_pcm

logger = logging.getLogger(__name__)

_BASE = "https://silk-api.rumik.ai"

#: Fixed by the API — every response is 24 kHz mono signed 16-bit.
_NATIVE_RATE = 24_000

#: Preset voices for the `mulberry` model.
_SPEAKERS: tuple[tuple[str, str], ...] = (
    ("emma", "female"), ("mia", "female"), ("sophia", "female"), ("ava", "female"),
    ("ira", "female"), ("siya", "female"), ("aisha", "female"), ("zoya", "female"),
    ("lucas", "male"), ("noah", "male"), ("theo", "male"), ("adam", "male"),
)
_SPEAKER_NAMES = frozenset(name for name, _ in _SPEAKERS)

#: The API rejects anything longer. Our sentence chunker stays well under this,
#: but a single very long sentence could reach it.
_MAX_CHARS = 2_000


@register
class RumikTTS(TTSProvider):
    info = ProviderInfo(
        id=TTSProviderId.RUMIK,
        name="Rumik Silk",
        modality=Modality.TTS,
        credential_keys=("RUMIK_API_KEY",),
        models=("mulberry", "muga"),
        # Silk has a WebSocket streaming endpoint; this adapter uses the simpler
        # HTTP path and emits the clip as one chunk. See `stream()`.
        supports_streaming=False,
        supports_voice_listing=True,
        pricing={"default": Pricing(per_audio_minute=0.005)},
        docs_url="https://docs.rumik.ai/api-reference/speech/synthesize-speech",
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._http = HTTPClient(
            self.id, base_url=kwargs.get("base_url") or _BASE, total_timeout_s=60.0
        )

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.require_credential()}",
            "Content-Type": "application/json",
        }

    def _payload(self, text: str, voice: VoiceSettings) -> dict[str, Any]:
        model = (self.model or "mulberry").lower()

        payload: dict[str, Any] = {
            "text": text[:_MAX_CHARS],
            "model": model,
            "temperature": voice.temperature,
        }

        if model == "mulberry":
            # mulberry requires a speaker or a description. Prefer an explicit
            # speaker id; fall back to a description so a misconfigured agent
            # still produces audio instead of a 4xx mid-call.
            speaker = (voice.voice_id or self.options.get("voice_id") or "").lower()
            if speaker in _SPEAKER_NAMES:
                payload["speaker"] = speaker
            else:
                if speaker:
                    logger.warning(
                        "rumik: '%s' is not a mulberry speaker; using a description instead",
                        speaker,
                    )
                payload["description"] = (
                    self.options.get("description")
                    or "A clear, natural, professional voice with warm delivery."
                )
        elif tone := self.options.get("tone"):
            # muga steers delivery from a tone tag prefixed to the text.
            payload["text"] = f"[{tone}] {payload['text']}"[:_MAX_CHARS]

        for key in ("top_p", "top_k", "repetition_penalty", "max_new_tokens"):
            if (value := self.options.get(key)) is not None:
                payload[key] = value

        return payload

    async def synthesize(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AudioChunk:
        voice = voice or VoiceSettings()

        data = await self._http.post_bytes(
            "/v1/tts", self._payload(text, voice), headers=self._headers()
        )
        if not data:
            raise ProviderError("empty audio response", provider=self.id)

        # Documented as audio/wav; tolerate bare PCM in case that changes.
        pcm, rate = wav_to_pcm(data) if data[:4] == b"RIFF" else (data, _NATIVE_RATE)

        return AudioChunk(
            data=pcm, fmt=AudioFormat(sample_rate=rate, encoding="pcm_s16le"), is_final=True
        )

    async def stream(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AsyncIterator[AudioChunk]:
        """Emit the whole clip as one chunk.

        The HTTP endpoint returns a complete WAV, so there is nothing to stream
        incrementally — chunking a WAV mid-body would hand the engine a
        truncated header. Silk does offer a WebSocket streaming API for
        lower latency; wiring that up is the obvious next improvement if Rumik
        becomes an agent's primary voice rather than a fallback.
        """
        yield await self.synthesize(text, voice=voice, language=language)

    async def list_voices(self, language: str | None = None) -> list[Voice]:
        return [
            Voice(
                id=name,
                name=name.title(),
                provider=self.id,
                gender=gender,
                description="Silk mulberry preset voice",
            )
            for name, gender in _SPEAKERS
        ]

    async def health_check(self) -> bool:
        """Real check — synthesise one word and confirm audio comes back."""
        if not self.credential:
            return False
        try:
            chunk = await self.synthesize("Test.", voice=VoiceSettings())
            return len(chunk.data) > 0
        except ProviderError:
            return False

    async def aclose(self) -> None:
        await self._http.aclose()
        await super().aclose()
