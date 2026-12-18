"""Sarvam AI text-to-speech (Bulbul).

The only TTS for Indian languages. Bulbul speaks eleven of them - Hindi,
Indian English, Bengali, Gujarati, Kannada, Malayalam, Marathi, Odia, Punjabi,
Tamil and Telugu. Languages Sarvam can hear but not speak are answered in Hindi
(see ``LanguageSpec.speaks_as``), and this adapter applies the same rule
defensively so a stray Assamese request becomes Hindi audio, not an error.

Synthesis runs over Sarvam's streaming WebSocket rather than REST, for the same
reason as Deepgram's: REST renders the whole clip before answering, so every
reply would open with a pause proportional to its length. The socket protocol
is ``config`` (language, speaker, format) → ``text`` → ``flush``, then ``audio``
frames until a ``final`` completion event.

Sockets are pooled, as in :mod:`core.providers.tts.deepgram`, so the next
sentence can render while the current one plays. The pool's one hazard is a
sentence abandoned mid-stream (barge-in): its leftover audio is still in flight
on that socket. Sarvam has no "clear" command, so the socket is only reused once
it has been drained up to that sentence's ``final`` event.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import io
import json
import logging
import wave
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlencode

import aiohttp

from core.config import languages
from core.config.enums import Modality, TTSProviderId
from core.providers.base import (
    AudioChunk,
    AudioFormat,
    Pricing,
    ProviderAuthError,
    ProviderBadRequest,
    ProviderError,
    ProviderInfo,
    ProviderRateLimited,
    TTSProvider,
    Voice,
    VoiceSettings,
)
from core.providers.http import HTTPClient
from core.providers.registry import register

logger = logging.getLogger(__name__)

_WS_URL = "wss://api.sarvam.ai/text-to-speech/ws"

_DEFAULT_MODEL = "bulbul:v4-flash"

#: Rates the streaming socket accepts. Higher ones are REST-only.
_RATES = (8_000, 16_000, 22_050, 24_000)

#: The socket rejects longer text messages.
_MAX_CHARS = 2_500

#: Give up on a sentence that produces nothing - the session then reports it.
_FIRST_AUDIO_TIMEOUT_S = 10.0

#: How long an abandoned socket gets to reach its ``final`` event before it is
#: thrown away instead of reused.
_RECLAIM_TIMEOUT_S = 3.0

#: Bulbul's languages. Sarvam spells Odia ``od-IN`` here but ``or-IN`` on the
#: STT side; the registry uses ``or-IN``, so it is translated below.
_TTS_CODES: dict[str, str] = {
    "hi-IN": "hi-IN", "en-IN": "en-IN", "bn-IN": "bn-IN", "gu-IN": "gu-IN",
    "kn-IN": "kn-IN", "ml-IN": "ml-IN", "mr-IN": "mr-IN", "or-IN": "od-IN",
    "pa-IN": "pa-IN", "ta-IN": "ta-IN", "te-IN": "te-IN",
}

#: bulbul:v4-flash personas suited to phone support, from Sarvam's voice
#: catalogue (~220 in all). ``(id, display name, language)``. Gender is not
#: published for v4 personas, so it is left unset. Malayalam and Odia have no
#: dedicated personas; Sarvam documents that any v4 persona speaks them.
_V4_VOICES: tuple[tuple[str, str, str], ...] = (
    ("ritu_hi_customer", "Ritu (Hindi)", "hi-IN"),
    ("aparna_hi_customer", "Aparna (Hindi)", "hi-IN"),
    ("shubh_hi_customer", "Shubh (Hindi)", "hi-IN"),
    ("amit_hi_conversational", "Amit (Hindi)", "hi-IN"),
    ("ishita_enhi_customer", "Ishita (Hinglish)", "hi-IN"),
    ("simran_enhi_customer", "Simran (Hinglish)", "hi-IN"),
    ("sunny_enhi_customer", "Sunny (Hinglish)", "hi-IN"),
    ("shubh_enhi_ads", "Shubh (Hinglish)", "hi-IN"),
    ("neha_en_customer", "Neha (English)", "en-IN"),
    ("simran_en_customer", "Simran (English)", "en-IN"),
    ("shalini_en_customer", "Shalini (English)", "en-IN"),
    ("dev_en_conversational", "Dev (English)", "en-IN"),
    ("roopa_bn_conversational", "Roopa (Bengali)", "bn-IN"),
    ("arnab_bn_conversation", "Arnab (Bengali)", "bn-IN"),
    ("pooja_gu_customer", "Pooja (Gujarati)", "gu-IN"),
    ("bhavik_gu_conversation", "Bhavik (Gujarati)", "gu-IN"),
    ("chaitra_kn_conversation", "Chaitra (Kannada)", "kn-IN"),
    ("chetan_kn_conversation", "Chetan (Kannada)", "kn-IN"),
    ("ishita_mr_conversational", "Ishita (Marathi)", "mr-IN"),
    ("nilesh_mr_conversation", "Nilesh (Marathi)", "mr-IN"),
    ("anand_pa_customer", "Anand (Punjabi)", "pa-IN"),
    ("aravind_ta_ads", "Aravind (Tamil)", "ta-IN"),
    ("gokul_ta_narration", "Gokul (Tamil)", "ta-IN"),
    ("kavitha_te_conversation", "Kavitha (Telugu)", "te-IN"),
    ("pooja_te_conversation", "Pooja (Telugu)", "te-IN"),
)

#: Voice used when the agent has not pinned one: the first listed persona for
#: the language, falling back to a Hinglish support voice.
_V4_DEFAULT_BY_LANGUAGE: dict[str, str] = {}
for _vid, _name, _lang in _V4_VOICES:
    _V4_DEFAULT_BY_LANGUAGE.setdefault(_lang, _vid)
_V4_FALLBACK_VOICE = "ishita_enhi_customer"

#: bulbul:v3 speakers. Not interchangeable with v4 personas - Sarvam rejects a
#: speaker that does not belong to the selected model.
_V3_VOICES: tuple[tuple[str, str], ...] = (
    ("shubh", "male"), ("aditya", "male"), ("ritu", "female"), ("priya", "female"),
    ("neha", "female"), ("rahul", "male"), ("pooja", "female"), ("rohan", "male"),
    ("simran", "female"), ("kavya", "female"), ("amit", "male"), ("dev", "male"),
    ("ishita", "female"), ("shreya", "female"), ("kabir", "male"), ("tanya", "female"),
)


def wav_to_pcm(payload: bytes) -> tuple[bytes, int]:
    """Strip the WAV container, returning ``(pcm, sample_rate)``.

    Passing a RIFF header straight to the media transport produces an audible
    click at the start of every utterance, so it has to come off here. Also used
    by the Rumik adapter.
    """
    try:
        with wave.open(io.BytesIO(payload), "rb") as wav:
            return wav.readframes(wav.getnframes()), wav.getframerate()
    except (wave.Error, EOFError):
        # Not actually a WAV - assume it is already bare PCM.
        return payload, 22_050


def sarvam_tts_code(language: str | None) -> str:
    """Bulbul's code for ``language``, answering hear-only languages in Hindi."""
    spoken = languages.spoken_language(language or "hi-IN")
    if spoken in _TTS_CODES:
        return _TTS_CODES[spoken]
    # Not an Indian locale: an English agent (en-US, en-GB) gets the Indian
    # English voice; anything else Bulbul cannot speak falls back to Hindi.
    return "en-IN" if languages.get(spoken).base == "en" else "hi-IN"


def _nearest_rate(rate: int) -> int:
    return min(_RATES, key=lambda r: abs(r - rate))


@register
class SarvamTTS(TTSProvider):
    info = ProviderInfo(
        id=TTSProviderId.SARVAM,
        name="Sarvam AI TTS",
        modality=Modality.TTS,
        credential_keys=("SARVAM_API_KEY",),
        models=("bulbul:v4-flash", "bulbul:v3"),
        supports_streaming=True,
        supports_voice_listing=True,
        # ~₹1 per 1,000 characters on v4-flash (v3 is ~₹3).
        pricing={
            "default": Pricing(per_1k_characters=0.012),
            "bulbul:v3": Pricing(per_1k_characters=0.036),
        },
        docs_url="https://docs.sarvam.ai/api-reference/text-to-speech/stream",
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._http = HTTPClient(self.id, total_timeout_s=60.0)
        self._pool: asyncio.LifoQueue[aiohttp.ClientWebSocketResponse] = asyncio.LifoQueue()
        self._max_sockets = int(kwargs.get("max_sockets", 3))
        self._open_sockets = 0
        self._pool_lock = asyncio.Lock()
        #: The ``config`` last sent on each socket. Config is per-connection
        #: state, so a socket is only re-configured when it actually changes
        #: (a language switch mid-call, typically).
        self._configs: dict[int, dict[str, Any]] = {}
        self._reclaiming: set[asyncio.Task[None]] = set()

    # -- config --------------------------------------------------------------

    @property
    def _model(self) -> str:
        return self.model or _DEFAULT_MODEL

    def _speaker(self, voice: VoiceSettings, language_code: str) -> str:
        pinned = voice.voice_id or self.options.get("voice_id")
        if pinned:
            return str(pinned)
        if self._model.startswith("bulbul:v3"):
            return "shubh"
        registry_code = "or-IN" if language_code == "od-IN" else language_code
        return _V4_DEFAULT_BY_LANGUAGE.get(registry_code, _V4_FALLBACK_VOICE)

    def _config(self, voice: VoiceSettings, language: str | None) -> dict[str, Any]:
        code = sarvam_tts_code(language)
        return {
            "language_code": code,
            "speaker": self._speaker(voice, code),
            "speech_sample_rate": str(_nearest_rate(voice.sample_rate)),
            # Raw 16-bit PCM: what the engine plays, with no decode step.
            "output_audio_codec": "linear16",
            "pace": round(max(0.5, min(2.0, voice.speed)), 3),
            # Map expressiveness onto pitch variation, its nearest analogue.
            "pitch": round((voice.expressiveness - 0.5) * 0.5, 3),
            "loudness": 1.0,
            "temperature": round(max(0.01, min(1.0, voice.temperature)), 3),
            # Lets Bulbul normalise numbers, dates and mixed-script text
            # ("₹500", "10:30") into speakable words.
            "enable_preprocessing": True,
        }

    # -- pool ------------------------------------------------------------------

    async def _acquire(self) -> aiohttp.ClientWebSocketResponse:
        async with self._pool_lock:
            while not self._pool.empty():
                ws = self._pool.get_nowait()
                if not ws.closed:
                    return ws
                self._forget(ws)

            if self._open_sockets < self._max_sockets:
                query = {"model": self._model, "send_completion_event": "true"}
                ws = await self._http.ws_connect(
                    f"{_WS_URL}?{urlencode(query)}",
                    headers={"Api-Subscription-Key": self.require_credential()},
                    heartbeat=20.0,
                )
                self._open_sockets += 1
                logger.info(
                    "sarvam TTS socket open (%s, %d/%d)",
                    self._model, self._open_sockets, self._max_sockets,
                )
                return ws

        ws = await self._pool.get()
        if ws.closed:
            async with self._pool_lock:
                self._forget(ws)
            return await self._acquire()
        return ws

    def _forget(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self._open_sockets = max(0, self._open_sockets - 1)
        self._configs.pop(id(ws), None)

    def _release(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        if ws.closed:
            self._forget(ws)
            return
        self._pool.put_nowait(ws)

    async def _discard(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self._forget(ws)
        with contextlib.suppress(Exception):
            await ws.close()

    def _reclaim(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Return an abandoned socket to the pool once it has drained.

        Without this, the next sentence would read the abandoned sentence's
        leftover audio and stop at *its* ``final`` event, and every reply from
        then on would be one sentence behind. Runs in the background because it
        is reached from the barge-in path, where nothing may block.
        """
        task = asyncio.create_task(self._drain_and_release(ws))
        self._reclaiming.add(task)
        task.add_done_callback(self._reclaiming.discard)

    async def _drain_and_release(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        try:
            await asyncio.wait_for(self._drain_to_final(ws), timeout=_RECLAIM_TIMEOUT_S)
        except Exception:  # noqa: BLE001 - a timeout is as disqualifying as an error
            logger.debug("sarvam TTS socket did not drain; dropping it")
            await self._discard(ws)
            return
        async with self._pool_lock:
            self._release(ws)

    async def _drain_to_final(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while True:
            msg = await ws.receive()
            if msg.type is aiohttp.WSMsgType.TEXT:
                if _is_final(json.loads(msg.data)):
                    return
            elif msg.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.ERROR,
            ):
                raise ProviderError("socket closed while draining", provider=self.id)

    async def _drain_pool(self) -> None:
        while not self._pool.empty():
            with contextlib.suppress(Exception):
                await self._pool.get_nowait().close()
        self._open_sockets = 0
        self._configs.clear()

    # -- synthesis -------------------------------------------------------------

    async def stream(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AsyncIterator[AudioChunk]:
        voice = voice or VoiceSettings()
        text = text.strip()
        if not text:
            return
        if len(text) > _MAX_CHARS:
            # The sentence chunker keeps well under this; a pathological single
            # sentence is truncated rather than failing the whole turn.
            logger.warning("sarvam TTS: truncating %d-char input", len(text))
            text = text[:_MAX_CHARS]

        config = self._config(voice, language)
        fmt = AudioFormat(sample_rate=int(config["speech_sample_rate"]), encoding="pcm_s16le")

        ws = await self._acquire()
        healthy = True
        #: True only once this sentence's `final` event has been read - the
        #: proof that nothing of ours is left on the socket.
        drained = False
        try:
            produced = False
            #: A config sent to an already-configured socket flushes its (empty)
            #: buffer first, which may produce a `final` of its own ahead of our
            #: audio. Up to one such early `final` is not ours to stop on.
            stray_finals = 0
            try:
                previous = self._configs.get(id(ws))
                if previous != config:
                    await ws.send_str(json.dumps({"type": "config", "data": config}))
                    self._configs[id(ws)] = config
                    if previous is not None:
                        stray_finals = 1
                await ws.send_str(json.dumps({"type": "text", "data": {"text": text}}))
                await ws.send_str(json.dumps({"type": "flush"}))

                while True:
                    msg = await asyncio.wait_for(ws.receive(), timeout=_FIRST_AUDIO_TIMEOUT_S)

                    if msg.type is aiohttp.WSMsgType.TEXT:
                        event = json.loads(msg.data)
                        kind = event.get("type")
                        if kind == "audio":
                            pcm = _decode_audio(event.get("data") or {})
                            if pcm:
                                produced = True
                                yield AudioChunk(data=pcm, fmt=fmt)
                        elif _is_final(event):
                            if not produced and stray_finals:
                                stray_finals -= 1
                                continue
                            drained = True
                            break
                        elif kind == "error":
                            raise _error_from(event.get("data") or {}, self.id)

                    elif msg.type in (
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.ERROR,
                    ):
                        raise ProviderError("socket closed mid-utterance", provider=self.id)

                if not produced:
                    raise ProviderError("no audio returned", provider=self.id)

                yield AudioChunk(data=b"", fmt=fmt, is_final=True)

            except asyncio.TimeoutError as exc:
                healthy = False
                raise ProviderError("timed out waiting for audio", provider=self.id) from exc
            except ProviderError:
                healthy = False
                raise
            except (aiohttp.ClientError, ConnectionResetError) as exc:
                healthy = False
                raise ProviderError(f"socket failed: {exc}", provider=self.id) from exc
        finally:
            if not healthy:
                await self._discard(ws)
            elif drained:
                self._release(ws)
            else:
                # Abandoned mid-sentence (barge-in): drain before reuse.
                self._reclaim(ws)

    async def synthesize(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AudioChunk:
        voice = voice or VoiceSettings()
        rate = _nearest_rate(voice.sample_rate)
        buffer = bytearray()
        async for chunk in self.stream(text, voice=voice, language=language):
            buffer.extend(chunk.data)
            rate = chunk.fmt.sample_rate
        return AudioChunk(
            data=bytes(buffer), fmt=AudioFormat(sample_rate=rate, encoding="pcm_s16le"), is_final=True
        )

    async def list_voices(self, language: str | None = None) -> list[Voice]:
        spoken = tuple(_TTS_CODES)
        if self._model.startswith("bulbul:v3"):
            return [
                Voice(id=vid, name=vid.title(), provider=self.id, gender=gender, languages=spoken)
                for vid, gender in _V3_VOICES
            ]
        voices = [
            Voice(id=vid, name=name, provider=self.id, languages=(lang,))
            for vid, name, lang in _V4_VOICES
        ]
        if language:
            wanted = languages.spoken_language(language)
            matching = [v for v in voices if wanted in v.languages]
            # Malayalam/Odia have no dedicated personas - offer them all.
            return matching or voices
        return voices

    async def aclose(self) -> None:
        for task in list(self._reclaiming):
            task.cancel()
        if self._reclaiming:
            await asyncio.gather(*self._reclaiming, return_exceptions=True)
        async with self._pool_lock:
            await self._drain_pool()
        await self._http.aclose()
        await super().aclose()


def _is_final(event: dict[str, Any]) -> bool:
    return event.get("type") == "event" and (event.get("data") or {}).get("event_type") == "final"


def _decode_audio(data: dict[str, Any]) -> bytes:
    """Base64 audio frame → bare PCM.

    ``linear16`` arrives as ``audio/pcm``, i.e. headerless; a RIFF header is
    still stripped if one ever appears, because playing it is an audible click.
    """
    raw = data.get("audio")
    if not raw:
        return b""
    payload = base64.b64decode(raw)
    if payload[:4] == b"RIFF":
        payload, _ = wav_to_pcm(payload)
    return payload


def _error_from(data: dict[str, Any], provider: str) -> ProviderError:
    code = data.get("code")
    message = f"{code}: {data.get('message') or 'synthesis error'}"
    if code in (401, 403):
        return ProviderAuthError(message, provider=provider)
    if code == 429:
        return ProviderRateLimited(message, provider=provider)
    if code in (400, 422):
        return ProviderBadRequest(message, provider=provider)
    return ProviderError(message, provider=provider)
