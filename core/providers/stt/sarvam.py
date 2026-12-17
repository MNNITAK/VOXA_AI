"""Sarvam AI speech-to-text (Saaras).

The primary STT for Indian languages: Saaras hears all 22 scheduled languages
plus Indian English, detects which one is being spoken, and handles code-mixed
speech ("mera order kab aayega?") that single-language models mangle.

Streaming runs over Sarvam's realtime WebSocket. Every message in both
directions is a JSON text frame tagged with ``event``: audio goes up as base64
PCM in ``audio_input`` frames, and transcripts come back as
``transcript.partial`` (interim) and ``transcript.final`` (end of utterance, by
Sarvam's own VAD).

Two behaviours matter for failover:

* The stream waits for ``session.begin`` before handing itself to the engine.
  Sarvam validates the key, model and language *after* the handshake, so without
  this a bad configuration would look like a healthy stream that silently never
  transcribes - and the chain would never move on to Deepgram.
* A language Sarvam does not hear is refused before connecting, with
  :class:`ProviderBadRequest`, so the chain skips straight to the next link.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlencode

import aiohttp

from core.config import languages
from core.config.enums import Modality, STTProviderId
from core.providers.base import (
    ENGINE_FORMAT,
    AudioFormat,
    Pricing,
    ProviderAuthError,
    ProviderBadRequest,
    ProviderError,
    ProviderInfo,
    ProviderRateLimited,
    ProviderTimeout,
    STTProvider,
    STTStream,
    Transcript,
)
from core.providers.http import HTTPClient
from core.providers.registry import register
from core.providers.stt.openai import pcm_to_wav

logger = logging.getLogger(__name__)

_WS_URL = "wss://api.sarvam.ai/speech-to-text-realtime/ws"
_REST_BASE = "https://api.sarvam.ai"

_DEFAULT_MODEL = "saaras:v4"

#: The socket only accepts these input rates; anything else closes it (4000).
_RATES = (8_000, 16_000)

#: Sarvam rejects audio frames larger than this on its fast path. Engine frames
#: are a few hundred bytes, so splitting only matters for a large flush.
_MAX_FRAME_BYTES = 16_000

#: How long to wait for ``session.begin`` before trusting the stream anyway.
#: Long enough to catch a rejected configuration, short enough that a server
#: which does not send it promptly does not delay the call.
_SESSION_BEGIN_TIMEOUT_S = 3.0

#: Error codes Sarvam marks fatal, mapped onto the hierarchy that drives
#: failover. Anything unlisted becomes a plain (retryable) ProviderError.
_FATAL_ERRORS: dict[str, type[ProviderError]] = {
    "invalid_subscription_key": ProviderAuthError,
    "invalid_request": ProviderBadRequest,
    "invalid_model": ProviderBadRequest,
    "inactivity_timeout": ProviderTimeout,
}


def sarvam_stt_code(language: str | None) -> str | None:
    """Sarvam's code for ``language``, or ``None`` when Saaras does not hear it."""
    spec = languages.get(language)
    if STTProviderId.SARVAM not in spec.preferred_stt:
        return None
    return spec.code_for(STTProviderId.SARVAM)


def _error_from(payload: dict[str, Any], provider: str) -> ProviderError:
    code = str(payload.get("code") or "error")
    message = f"{code}: {payload.get('message') or 'stream error'}"
    status = payload.get("status_code")
    if status == 429 or "rate" in code or "quota" in code:
        return ProviderRateLimited(message, provider=provider)
    cls = _FATAL_ERRORS.get(code, ProviderError)
    return cls(message, provider=provider)


def _error_from_close(code: int | None, provider: str) -> ProviderError:
    """Translate a close code the server sent without a preceding ``error``."""
    if code == 1003:
        return ProviderRateLimited("closed by server (1003: rate limit, quota or key)", provider=provider)
    if code == 4000:
        return ProviderBadRequest("closed by server (4000: configuration rejected)", provider=provider)
    if code == 1008:
        return ProviderTimeout("closed by server (1008: no audio)", provider=provider)
    return ProviderError(f"closed by server ({code})", provider=provider)


class SarvamStream(STTStream):
    """Live transcription socket.

    Mirrors :class:`~core.providers.stt.deepgram.DeepgramStream`: a reader task
    drains the socket into a queue so ``push_audio`` never waits on the network.
    A fatal error is put on the queue and *raised* from iteration, which is what
    tells the session to reopen STT on the next provider instead of carrying on
    deaf.
    """

    def __init__(self, ws: aiohttp.ClientWebSocketResponse, provider: str) -> None:
        self._ws = ws
        self._provider = provider
        self._queue: asyncio.Queue[Transcript | ProviderError | None] = asyncio.Queue()
        self._closed = False
        self._ending = False
        self._began = asyncio.Event()
        self._ended = asyncio.Event()
        self._error: ProviderError | None = None
        self.session_id: str | None = None
        self._reader = asyncio.create_task(self._read_loop(), name="sarvam-stt-reader")

    # ------------------------------------------------------------------ #
    #  Inbound
    # ------------------------------------------------------------------ #

    async def _read_loop(self) -> None:
        try:
            async for msg in self._ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        payload = json.loads(msg.data)
                    except ValueError:
                        logger.debug("sarvam: non-JSON frame dropped")
                        continue
                    self._handle(payload)
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    logger.warning("sarvam socket error: %s", self._ws.exception())
                    break
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                    break
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("sarvam reader failed")
        finally:
            # A server-side close we did not ask for is a failure: report it so
            # the session reopens on another provider.
            if not self._ending and self._error is None and not self._closed:
                self._fail(_error_from_close(self._ws.close_code, self._provider))
            self._began.set()
            self._ended.set()
            await self._queue.put(None)

    def _fail(self, error: ProviderError) -> None:
        if self._error is None:
            self._error = error
            self._queue.put_nowait(error)

    def _handle(self, payload: dict[str, Any]) -> None:
        event = payload.get("event")

        if event == "transcript.partial" or event == "transcript.final":
            text = (payload.get("text") or "").strip()
            final = event == "transcript.final"
            if not text and not final:
                return
            start_s, end_s = payload.get("start_s"), payload.get("end_s")
            self._queue.put_nowait(
                Transcript(
                    text=text,
                    is_final=final,
                    # Sarvam reports no per-utterance confidence.
                    confidence=1.0,
                    language=payload.get("language") or None,
                    start_ms=float(start_s) * 1000 if start_s is not None else 0.0,
                    end_ms=float(end_s) * 1000 if end_s is not None else 0.0,
                    provider=self._provider,
                    # A final is emitted when Sarvam's VAD closes the utterance,
                    # which is its end-of-utterance signal.
                    endpoint=final,
                )
            )
            return

        if event == "session.begin":
            self.session_id = payload.get("request_id")
            self._began.set()
            return

        if event == "session.end":
            self._ended.set()
            return

        if event == "error":
            if payload.get("is_fatal"):
                logger.warning("sarvam fatal error: %s", payload)
                self._fail(_error_from(payload, self._provider))
                self._began.set()
            else:
                logger.info("sarvam non-fatal error: %s", payload.get("code"))
            return

        # vad.speech_start / vad.speech_end, config.updated, pong: the engine
        # runs its own VAD, so nothing here needs acting on.

    async def wait_ready(self, timeout: float = _SESSION_BEGIN_TIMEOUT_S) -> None:
        """Wait for ``session.begin``; raise if the session was rejected."""
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._began.wait(), timeout)
        if self._error is not None:
            raise self._error

    # ------------------------------------------------------------------ #
    #  Outbound
    # ------------------------------------------------------------------ #

    async def push_audio(self, data: bytes) -> None:
        if self._closed or self._ws.closed or not data:
            return
        try:
            for i in range(0, len(data), _MAX_FRAME_BYTES):
                chunk = data[i : i + _MAX_FRAME_BYTES]
                await self._ws.send_str(
                    json.dumps(
                        {"event": "audio_input", "audio": base64.b64encode(chunk).decode("ascii")}
                    )
                )
        except (ConnectionResetError, aiohttp.ClientError) as exc:
            self._closed = True
            raise ProviderError(f"audio send failed: {exc}", provider=self._provider) from exc

    async def flush(self) -> None:
        """No-op: Sarvam endpoints utterances with its own VAD.

        ``flush`` exists on the socket only in manual-endpointing mode, and
        sending it in VAD mode is an error.
        """

    async def __aiter__(self) -> AsyncIterator[Transcript]:  # type: ignore[override]
        while True:
            item = await self._queue.get()
            if item is None:
                return
            if isinstance(item, ProviderError):
                raise item
            yield item

    async def stop_stream(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._ending = True
        try:
            if not self._ws.closed:
                # `end` makes Sarvam finalise buffered audio and reply with
                # `session.end`; the server leaves closing the socket to us.
                await self._ws.send_str(json.dumps({"event": "end"}))
                with contextlib.suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self._ended.wait(), timeout=1.5)
                await asyncio.wait_for(self._ws.close(), timeout=2.0)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            logger.debug("sarvam close was not graceful", exc_info=True)
        finally:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
            await self._queue.put(None)


@register
class SarvamSTT(STTProvider):
    info = ProviderInfo(
        id=STTProviderId.SARVAM,
        name="Sarvam AI",
        modality=Modality.STT,
        credential_keys=("SARVAM_API_KEY",),
        models=("saaras:v4", "saaras:v3-realtime"),
        supports_streaming=True,
        supports_realtime=True,
        supports_language_detection=True,
        # ~₹30 per hour of audio.
        pricing={"default": Pricing(per_audio_minute=0.006)},
        docs_url="https://docs.sarvam.ai/api-reference/speech-to-text/transcribe/realtime/ws",
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._http = HTTPClient(self.id, base_url=_REST_BASE, total_timeout_s=30.0)

    def _query(self, *, language_code: str, sample_rate: int) -> dict[str, str]:
        opts = self.options
        return {
            "model": self.model or _DEFAULT_MODEL,
            "language_code": language_code,
            "sample_rate": str(sample_rate),
            "encoding": "linear16",
            # `codemix` keeps English words in Latin script inside an Indic
            # sentence, which is how callers actually talk and what the LLM
            # reads best. `transcribe` is available for single-language lines.
            "mode": str(opts.get("mode", "codemix")),
            "stream_type": str(opts.get("stream_type", "balanced")),
            "endpointing": "vad",
            # Trailing silence before Sarvam closes an utterance. Its 1000 ms
            # default is tuned for dictation; the engine's own turn detector
            # still decides when the caller has finished, so this only needs to
            # be short enough not to delay that decision.
            "silence_duration_ms": str(opts.get("silence_duration_ms", 600)),
            "min_speech_duration_ms": str(opts.get("min_speech_duration_ms", 200)),
        }

    async def start_stream(
        self,
        *,
        language: str | None = None,
        sample_rate: int = 16_000,
        detect_language: bool = False,
        candidates: list[str] | None = None,
    ) -> STTStream:
        key = self.require_credential()

        if detect_language:
            # Saaras has no candidate list; it chooses among everything it hears.
            language_code = "auto"
        else:
            code = sarvam_stt_code(language)
            if code is None:
                raise ProviderBadRequest(
                    f"Sarvam does not transcribe {languages.get(language).name}",
                    provider=self.id,
                )
            language_code = code

        if sample_rate not in _RATES:
            # The engine feeds 16 kHz; anything else is a configuration error
            # worth failing over on rather than sending audio Sarvam will drop.
            raise ProviderBadRequest(
                f"Sarvam streaming accepts {_RATES} Hz, not {sample_rate}", provider=self.id
            )

        query = self._query(language_code=language_code, sample_rate=sample_rate)
        ws = await self._http.ws_connect(
            f"{_WS_URL}?{urlencode(query)}",
            headers={"Api-Subscription-Key": key},
            heartbeat=15.0,
        )
        stream = SarvamStream(ws, self.id)
        try:
            await stream.wait_ready()
        except ProviderError:
            await stream.stop_stream()
            raise
        logger.info(
            "sarvam stream open (model=%s lang=%s mode=%s)",
            query["model"], language_code, query["mode"],
        )
        return stream

    async def transcribe(
        self,
        audio: bytes,
        *,
        fmt: AudioFormat = ENGINE_FORMAT,
        language: str | None = None,
        detect_language: bool = False,
    ) -> Transcript:
        """One-shot REST transcription (e.g. the provider test button)."""
        key = self.require_credential()

        form = aiohttp.FormData()
        form.add_field("file", pcm_to_wav(audio, fmt), filename="audio.wav", content_type="audio/wav")
        form.add_field("model", self.model or _DEFAULT_MODEL)
        form.add_field("mode", str(self.options.get("mode", "codemix")))
        # "unknown" is the REST endpoint's auto-detect sentinel.
        code = None if detect_language else sarvam_stt_code(language)
        form.add_field("language_code", code or "unknown")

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
