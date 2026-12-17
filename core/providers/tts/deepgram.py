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

#: How long a socket abandoned mid-sentence gets to come back clean before it
#: is thrown away instead. Generous: reclaiming is off the critical path, and a
#: reconnect costs the next sentence real latency.
_RECLAIM_TIMEOUT_S = 2.0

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
        #: Background reclaim tasks, held so they are not garbage collected
        #: mid-drain. See :meth:`_reclaim`.
        self._reclaiming: set[asyncio.Task[None]] = set()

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

    def _reclaim(self, ws: aiohttp.ClientWebSocketResponse, rate: int) -> None:
        """Return a socket abandoned mid-sentence to the pool - once it is empty.

        This is the fix for the worst failure mode this class has.

        A sentence the engine stops consuming - a barge-in, or a new caller turn
        superseding the reply - leaves the rest of that sentence's audio, and
        its ``Flushed`` marker, sitting in the client's receive buffer. Putting
        the socket straight back in the pool means the *next* sentence sends its
        ``Speak``, reads the *previous* sentence's leftover audio, plays it, and
        stops at the stale ``Flushed`` before a single byte of its own audio
        arrives. Its real audio then waits for the sentence after that.

        So the offset does not heal: from the first interruption onward every
        reply is one sentence behind, which on a live call sounds exactly like
        the agent answering the previous question, with a click at each splice.
        Sending ``Clear`` alone does not help - it stops the *server*, while the
        frames already in flight are the problem.

        Draining happens on a background task because this runs during the
        abandon path, where the caller is waiting for the agent to stop talking
        and nothing may block.
        """
        task = asyncio.create_task(self._drain_and_release(ws, rate))
        self._reclaiming.add(task)
        task.add_done_callback(self._reclaiming.discard)

    async def _drain_and_release(
        self, ws: aiohttp.ClientWebSocketResponse, rate: int
    ) -> None:
        try:
            await asyncio.wait_for(self._drain_to_cleared(ws), timeout=_RECLAIM_TIMEOUT_S)
        except Exception:  # noqa: BLE001 - a timeout is as disqualifying as an error
            # A socket whose state we cannot prove is worse than no socket.
            logger.debug("deepgram TTS socket did not come back clean; dropping it")
            await self._discard(ws)
            return

        async with self._pool_lock:
            # The pool may have been rebuilt at a different rate while we drained.
            if self._pool_rate is not None and self._pool_rate != rate:
                await self._discard(ws)
                return
            self._release(ws)

    async def _drain_to_cleared(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        """Discard everything the abandoned sentence left behind."""
        await ws.send_str(json.dumps({"type": "Clear"}))

        while True:
            msg = await ws.receive()

            if msg.type is aiohttp.WSMsgType.TEXT:
                if json.loads(msg.data).get("type") == "Cleared":
                    return
                # A stale `Flushed`, a Warning, a Metadata frame: all belong to
                # the sentence we abandoned. Keep draining.
            elif msg.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.ERROR,
            ):
                raise ProviderError("socket closed while draining", provider=self.id)
            # BINARY: leftover audio from the abandoned sentence. Dropped.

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
        #: True only once `Flushed` has been read, which is the one and only
        #: proof that this socket has nothing of ours left on it.
        drained = False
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
                            drained = True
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
                # barge-in. `drained` stays False, so the socket goes to
                # `_reclaim` rather than back into the pool: whatever Deepgram
                # already sent is still queued on it, and the next sentence
                # would play that instead of its own text.
                raise
        finally:
            if not healthy:
                await self._discard(ws)
            elif drained:
                self._release(ws)
            else:
                self._reclaim(ws, voice.sample_rate)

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
        for task in list(self._reclaiming):
            task.cancel()
        if self._reclaiming:
            await asyncio.gather(*self._reclaiming, return_exceptions=True)
        async with self._pool_lock:
            await self._drain_pool()
        await self._http.aclose()
        await super().aclose()
