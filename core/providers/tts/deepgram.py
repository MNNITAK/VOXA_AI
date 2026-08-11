"""Deepgram Aura text-to-speech.

Uses the **WebSocket** synthesis API by default, not the REST one. That choice
is worth explaining, because it is the single biggest latency lever in the
platform:

    REST  /v1/speak     time-to-first-byte  1141 ms cold, 443 ms warm
    WS    /v1/speak     time-to-first-byte   355 ms, consistently

The REST endpoint renders the whole clip before it responds, so its TTFB scales
with the length of the sentence. On a phone call that reads as the agent
"thinking" for over a second before every reply, and callers start talking over
it. The socket streams PCM as it is generated, and stays open across turns so
later sentences pay no connection cost at all.

Sockets are pooled rather than shared. Two utterances must never interleave on
one connection - their audio would splice together - but a single lock-held
socket serialises synthesis, and that reintroduced the very gap this class
exists to remove: a short sentence finished playing before the next sentence's
request had even been sent. A small pool lets sentence N+1 render on its own
connection while sentence N is still playing, which is what the engine's
pipeline expects.

Aura is English-only, so the recommended-chain builder does not auto-select it
for other languages.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlencode

import aiohttp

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

_REST_URL = "https://api.deepgram.com/v1/speak"
_WS_URL = "wss://api.deepgram.com/v1/speak"

#: Give up on a sentence that produces nothing - the chain then fails over.
_FIRST_AUDIO_TIMEOUT_S = 10.0

_VOICES = (
    ("aura-2-thalia-en", "Thalia", "female"),
    ("aura-2-andromeda-en", "Andromeda", "female"),
    ("aura-2-apollo-en", "Apollo", "male"),
    ("aura-2-arcas-en", "Arcas", "male"),
    ("aura-asteria-en", "Asteria", "female"),
    ("aura-luna-en", "Luna", "female"),
    ("aura-orion-en", "Orion", "male"),
)


@register
class DeepgramTTS(TTSProvider):
    info = ProviderInfo(
        id=TTSProviderId.DEEPGRAM,
        name="Deepgram Aura",
        modality=Modality.TTS,
        credential_keys=("DEEPGRAM_API_KEY",),
        models=tuple(v[0] for v in _VOICES),
        supports_streaming=True,
        supports_voice_listing=True,
        pricing={"default": Pricing(per_1k_characters=0.030)},
        docs_url="https://developers.deepgram.com/docs/streaming-text-to-speech",
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._http = HTTPClient(self.id, total_timeout_s=60.0)
        #: Set ``use_websocket: false`` in provider options to force REST.
        self._use_ws = bool(kwargs.get("use_websocket", True))
        #: Free sockets, ready to reuse. Matches the engine's synthesis
        #: concurrency so sentences never queue behind one another.
        self._pool: asyncio.LifoQueue[aiohttp.ClientWebSocketResponse] = asyncio.LifoQueue()
        self._max_sockets = int(kwargs.get("max_sockets", 3))
        self._open_sockets = 0
        self._pool_lock = asyncio.Lock()
        #: Sample rate the pooled sockets were opened with. A change means the
        #: whole pool must be rebuilt - the rate is a connection parameter.
        self._pool_rate: int | None = None

    # -- shared ------------------------------------------------------------

    def _voice_model(self, voice: VoiceSettings) -> str:
        # Deepgram selects the voice via the model id, not a separate field.
        return voice.voice_id or self.model or "aura-2-thalia-en"

    def _query(self, voice: VoiceSettings) -> dict[str, str]:
        return {
            "model": self._voice_model(voice),
            "encoding": "linear16",
            "sample_rate": str(voice.sample_rate),
            "container": "none",
        }

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Token {self.require_credential()}",
            "Content-Type": "application/json",
        }

    # -- websocket ---------------------------------------------------------

    async def _acquire(self, voice: VoiceSettings) -> aiohttp.ClientWebSocketResponse:
        """Take a socket from the pool, opening one if capacity allows."""
        query = self._query(voice)
        rate = int(query["sample_rate"])

        async with self._pool_lock:
            if self._pool_rate is not None and self._pool_rate != rate:
                await self._drain_pool()
            self._pool_rate = rate

            while not self._pool.empty():
                ws = self._pool.get_nowait()
                if not ws.closed:
                    return ws
                self._open_sockets -= 1

            if self._open_sockets < self._max_sockets:
                ws = await self._http.ws_connect(
                    f"{_WS_URL}?{urlencode(query)}",
                    headers={"Authorization": f"Token {self.require_credential()}"},
                    heartbeat=20.0,
                )
                self._open_sockets += 1
                logger.info(
                    "deepgram TTS socket open (%s, %d/%d)",
                    query["model"],
                    self._open_sockets,
                    self._max_sockets,
                )
                return ws

        # At capacity - wait for one to come back.
        ws = await self._pool.get()
        if ws.closed:
            async with self._pool_lock:
                self._open_sockets -= 1
            return await self._acquire(voice)
        return ws

    def _release(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        if ws.closed:
            self._open_sockets = max(0, self._open_sockets - 1)
            return
        self._pool.put_nowait(ws)

    async def _discard(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Drop a broken socket instead of returning it to the pool."""
        self._open_sockets = max(0, self._open_sockets - 1)
        with contextlib.suppress(Exception):
            await ws.close()

    async def _drain_pool(self) -> None:
        while not self._pool.empty():
            with contextlib.suppress(Exception):
                await self._pool.get_nowait().close()
        self._open_sockets = 0
        self._pool_rate = None

    async def _stream_ws(
        self, text: str, voice: VoiceSettings
    ) -> AsyncIterator[AudioChunk]:
        fmt = AudioFormat(sample_rate=voice.sample_rate, encoding="pcm_s16le")

        ws = await self._acquire(voice)
        healthy = True
        try:
            produced = False
            try:
                await ws.send_str(json.dumps({"type": "Speak", "text": text}))
                await ws.send_str(json.dumps({"type": "Flush"}))

                while True:
                    msg = await asyncio.wait_for(ws.receive(), timeout=_FIRST_AUDIO_TIMEOUT_S)

                    if msg.type is aiohttp.WSMsgType.BINARY:
                        if msg.data:
                            produced = True
                            yield AudioChunk(data=msg.data, fmt=fmt)

                    elif msg.type is aiohttp.WSMsgType.TEXT:
                        event = json.loads(msg.data)
                        kind = event.get("type")
                        if kind == "Flushed":
                            break
                        if kind in ("Warning", "Error"):
                            raise ProviderError(
                                f"socket error: {event}", provider=self.id
                            )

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
            except GeneratorExit:
                # The consumer abandoned this utterance - almost always a
                # barge-in. Tell Deepgram to discard whatever it still has
                # buffered, or those samples would prepend the *next* sentence
                # that reuses this socket.
                with contextlib.suppress(Exception):
                    await ws.send_str(json.dumps({"type": "Clear"}))
                raise
        finally:
            if healthy:
                self._release(ws)
            else:
                await self._discard(ws)

    # -- rest --------------------------------------------------------------

    async def _stream_rest(
        self, text: str, voice: VoiceSettings
    ) -> AsyncIterator[AudioChunk]:
        fmt = AudioFormat(sample_rate=voice.sample_rate, encoding="pcm_s16le")
        url = f"{_REST_URL}?{urlencode(self._query(voice))}"

        async for chunk in self._http.stream_bytes(
            url, {"text": text}, headers=self._headers()
        ):
            yield AudioChunk(data=chunk, fmt=fmt)
        yield AudioChunk(data=b"", fmt=fmt, is_final=True)

    # -- interface ---------------------------------------------------------

    async def stream(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AsyncIterator[AudioChunk]:
        voice = voice or VoiceSettings()
        source = self._stream_ws(text, voice) if self._use_ws else self._stream_rest(text, voice)
        async for chunk in source:
            yield chunk

    async def synthesize(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AudioChunk:
        voice = voice or VoiceSettings()
        fmt = AudioFormat(sample_rate=voice.sample_rate, encoding="pcm_s16le")

        buffer = bytearray()
        async for chunk in self.stream(text, voice=voice, language=language):
            buffer.extend(chunk.data)
        return AudioChunk(data=bytes(buffer), fmt=fmt, is_final=True)

    async def list_voices(self, language: str | None = None) -> list[Voice]:
        return [
            Voice(id=vid, name=name, provider=self.id, gender=gender, languages=("en-US",))
            for vid, name, gender in _VOICES
        ]

    async def aclose(self) -> None:
        async with self._pool_lock:
            await self._drain_pool()
        await self._http.aclose()
        await super().aclose()
