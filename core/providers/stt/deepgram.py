"""Deepgram speech-to-text.

Deepgram is the default primary for most languages: it has genuine streaming
with server-side endpointing, and its ``speech_final`` signal is materially
faster than inferring end-of-turn from a silence timer on our side.
"""

from __future__ import annotations

import asyncio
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
    ProviderBadRequest,
    ProviderError,
    ProviderInfo,
    STTProvider,
    STTStream,
    Transcript,
    Word,
)
from core.providers.http import HTTPClient
from core.providers.registry import register

logger = logging.getLogger(__name__)

_WS_URL = "wss://api.deepgram.com/v1/listen"
_REST_URL = "https://api.deepgram.com/v1/listen"

#: Languages an Indian caller mixes, which Nova-3 hears together (``language=multi``).
_CODE_MIXED = ("en", "hi")


class DeepgramStream(STTStream):
    """Live transcription socket.

    A reader task drains the socket into a queue so ``push_audio`` never blocks
    on the network - the audio path must stay non-blocking or frames pile up and
    the caller hears the agent respond late.
    """

    def __init__(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        provider: str,
        locales: dict[str, str] | None = None,
    ) -> None:
        """``locales``: which locale a bare code stands for here ("en" → "en-IN")."""
        self._ws = ws
        self._locales = locales or {}
        self._provider = provider
        self._queue: asyncio.Queue[Transcript | None] = asyncio.Queue()
        self._closed = False
        self._reader = asyncio.create_task(self._read_loop(), name="deepgram-stt-reader")

    async def _read_loop(self) -> None:
        try:
            async for msg in self._ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    self._handle(json.loads(msg.data))
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    logger.warning("deepgram socket error: %s", self._ws.exception())
                    break
                elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                    break
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("deepgram reader failed")
        finally:
            await self._queue.put(None)

    def _handle(self, payload: dict[str, Any]) -> None:
        """Dispatch one socket message.

        Deepgram multiplexes several message types on this socket and they do
        **not** share a shape. Only ``Results`` carries a ``channel`` object;
        ``SpeechStarted`` and ``UtteranceEnd`` (both enabled by our
        ``vad_events`` / ``utterance_end_ms`` query params) carry ``channel`` as
        a *list* of channel indices. Assuming a dict here crashed the reader
        task on the first VAD event of every real call, which silently killed
        transcription for the rest of the conversation.
        """
        kind = payload.get("type")

        if kind == "UtteranceEnd":
            # Deepgram's own end-of-turn signal. Emitting it as an empty
            # endpoint transcript lets the turn detector close a turn even when
            # the final Results frame was already delivered.
            self._queue.put_nowait(
                Transcript(text="", is_final=True, endpoint=True, provider=self._provider)
            )
            return

        if kind != "Results":
            # Metadata, SpeechStarted, and anything Deepgram adds later.
            return

        channel = payload.get("channel")
        if not isinstance(channel, dict):
            return

        alternatives = channel.get("alternatives") or []
        if not alternatives:
            return

        alt = alternatives[0]
        text = (alt.get("transcript") or "").strip()
        if not text:
            return

        words = [
            Word(
                text=w.get("punctuated_word") or w.get("word", ""),
                start_ms=float(w.get("start", 0.0)) * 1000,
                end_ms=float(w.get("end", 0.0)) * 1000,
                confidence=float(w.get("confidence", 1.0)),
            )
            for w in (alt.get("words") or [])
        ]

        self._queue.put_nowait(
            Transcript(
                text=text,
                is_final=bool(payload.get("is_final")),
                confidence=float(alt.get("confidence", 1.0)),
                language=self._language(channel, payload, alt),
                words=words,
                start_ms=float(payload.get("start", 0.0)) * 1000,
                end_ms=(float(payload.get("start", 0.0)) + float(payload.get("duration", 0.0))) * 1000,
                provider=self._provider,
                # Deepgram sets speech_final when *it* detects end-of-utterance.
                endpoint=bool(payload.get("speech_final")),
            )
        )

    def _language(self, *sources: dict[str, Any]) -> str | None:
        for source in sources:
            # ``languages`` comes with ``language=multi``, most spoken first.
            detected = source.get("detected_language") or next(iter(source.get("languages") or ()), None)
            if detected:
                return self._locales.get(detected.split("-")[0], detected)
        return None

    async def push_audio(self, data: bytes) -> None:
        if self._closed or self._ws.closed:
            return
        try:
            await self._ws.send_bytes(data)
        except (ConnectionResetError, aiohttp.ClientError) as exc:
            self._closed = True
            raise ProviderError(f"audio send failed: {exc}", provider=self._provider) from exc

    async def flush(self) -> None:
        """Ask Deepgram to finalise its buffer immediately."""
        if not self._closed and not self._ws.closed:
            try:
                await self._ws.send_str(json.dumps({"type": "Finalize"}))
            except Exception:  # noqa: BLE001
                logger.debug("deepgram finalize failed", exc_info=True)

    async def __aiter__(self) -> AsyncIterator[Transcript]:  # type: ignore[override]
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    async def stop_stream(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if not self._ws.closed:
                # CloseStream lets Deepgram flush pending audio before hanging up.
                await self._ws.send_str(json.dumps({"type": "CloseStream"}))
                await asyncio.wait_for(self._ws.close(), timeout=2.0)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            logger.debug("deepgram close was not graceful", exc_info=True)
        finally:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
            await self._queue.put(None)


@register
class DeepgramSTT(STTProvider):
    info = ProviderInfo(
        id=STTProviderId.DEEPGRAM,
        name="Deepgram",
        modality=Modality.STT,
        credential_keys=("DEEPGRAM_API_KEY",),
        models=("nova-3", "nova-2", "nova-2-phonecall", "enhanced", "base"),
        supports_streaming=True,
        supports_realtime=True,
        supports_language_detection=True,
        pricing={"default": Pricing(per_audio_minute=0.0059)},
        docs_url="https://developers.deepgram.com/docs/streaming",
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._http = HTTPClient(self.id, total_timeout_s=30.0)

    def _follows(self, spoken: languages.LanguageSpec) -> bool:
        return (self.model or "").startswith("nova-3") and spoken.base in _CODE_MIXED

    def _query(
        self,
        *,
        language: str | None,
        sample_rate: int,
        detect_language: bool,
        streaming: bool,
    ) -> dict[str, Any]:
        spoken = languages.get(language)
        params: dict[str, Any] = {
            "model": self.model or "nova-2",
            "punctuate": "true",
            "smart_format": "true",
            "encoding": "linear16",
            "sample_rate": str(sample_rate),
            "channels": "1",
        }

        if detect_language and not streaming:
            params["detect_language"] = "true"
        elif detect_language:
            # Detection exists only for recordings. On a stream, Nova-3 follows a
            # caller between the languages it is told to expect; for the rest it
            # has to be given the one language.
            if self._follows(spoken):
                params["language"] = "multi"
                params["language_hint"] = list(_CODE_MIXED)
            elif code := spoken.provider_codes.get(self.id):
                params["language"] = code
            else:
                raise ProviderBadRequest(
                    f"Deepgram does not transcribe {spoken.name}", provider=self.id
                )
        elif language:
            params["language"] = languages.get(language).code_for(self.id)

        if streaming:
            params.update(
                {
                    "interim_results": "true",
                    # Deepgram's own endpointing, in ms of trailing silence. The
                    # engine still runs its own timer as a backstop, but this
                    # fires first and is the reason turns feel snappy.
                    # 300 ms is Deepgram's default and it is tuned for
                    # transcription, not conversation: it ends an utterance in
                    # the pause between two halves of one sentence, so "I'd
                    # like to book" and "an appointment for Tuesday" arrive as
                    # separate turns and fire two replies, the first answering
                    # half a question. Waiting longer costs response time and
                    # buys a turn that is actually a whole thought.
                    "endpointing": str(self.options.get("endpointing_ms", 550)),
                    "vad_events": "true",
                    "utterance_end_ms": str(self.options.get("utterance_end_ms", 1200)),
                }
            )

        if keywords := self.options.get("keywords"):
            params["keywords"] = keywords
        return params

    async def start_stream(
        self,
        *,
        language: str | None = None,
        sample_rate: int = 16_000,
        detect_language: bool = False,
        candidates: list[str] | None = None,
    ) -> STTStream:
        key = self.require_credential()
        query = self._query(
            language=language, sample_rate=sample_rate, detect_language=detect_language, streaming=True
        )
        url = f"{_WS_URL}?{urlencode(query, doseq=True)}"
        ws = await self._http.ws_connect(
            url, headers={"Authorization": f"Token {key}"}, heartbeat=15.0
        )
        logger.info("deepgram stream open (model=%s lang=%s)", query["model"], query.get("language", "auto"))
        locales = {}
        for code in reversed([*([language] if language else []), *(candidates or [])]):
            locales[languages.get(code).base] = languages.get(code).code
        return DeepgramStream(ws, self.id, locales)

    async def transcribe(
        self,
        audio: bytes,
        *,
        fmt: AudioFormat = ENGINE_FORMAT,
        language: str | None = None,
        detect_language: bool = False,
    ) -> Transcript:
        key = self.require_credential()
        query = self._query(
            language=language,
            sample_rate=fmt.sample_rate,
            detect_language=detect_language,
            streaming=False,
        )
        payload = await self._http.post_bytes(
            f"{_REST_URL}?{urlencode(query)}",
            data=audio,
            headers={"Authorization": f"Token {key}", "Content-Type": "audio/raw"},
        )
        data = json.loads(payload)
        channels = (data.get("results") or {}).get("channels") or []
        if not channels or not channels[0].get("alternatives"):
            return Transcript(text="", is_final=True, provider=self.id)

        alt = channels[0]["alternatives"][0]
        return Transcript(
            text=(alt.get("transcript") or "").strip(),
            is_final=True,
            confidence=float(alt.get("confidence", 1.0)),
            language=channels[0].get("detected_language"),
            provider=self.id,
            endpoint=True,
        )

    async def health_check(self) -> bool:
        if not self.credential:
            return False
        try:
            await self._http.get_json(
                "https://api.deepgram.com/v1/projects",
                headers={"Authorization": f"Token {self.credential}"},
            )
            return True
        except ProviderError:
            return False

    async def aclose(self) -> None:
        await self._http.aclose()
        await super().aclose()
