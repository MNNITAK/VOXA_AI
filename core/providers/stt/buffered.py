"""Buffered-stream shim for STT providers with no realtime API.

Whisper, Sarvam and Google's synchronous endpoint only accept complete audio
files. Rather than teach the engine about that distinction, this shim presents
the same :class:`STTStream` interface: it accumulates PCM, and on
:meth:`flush` (which the engine calls at end-of-turn) transcribes the buffer and
emits one final :class:`Transcript`.

The tradeoff is real and worth stating: there are no interim results, and
latency is one full transcription round-trip after the caller stops speaking
instead of overlapping with their speech. That is exactly why these providers
belong in *fallback* positions - they keep a call alive when the realtime
primary dies, at a cost the caller notices but survives.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Any

from core.providers.base import AudioFormat, ProviderError, STTStream, Transcript

logger = logging.getLogger(__name__)

#: ``(audio_bytes, format) -> Transcript``
TranscribeFn = Callable[[bytes, AudioFormat], Coroutine[Any, Any, Transcript]]


class BufferedSTTStream(STTStream):
    def __init__(
        self,
        transcribe: TranscribeFn,
        fmt: AudioFormat,
        provider: str,
        *,
        max_buffer_s: float = 30.0,
        min_speech_s: float = 0.25,
    ) -> None:
        self._transcribe = transcribe
        self._fmt = fmt
        self._provider = provider
        self._buffer = bytearray()
        self._queue: asyncio.Queue[Transcript | None] = asyncio.Queue()
        self._closed = False
        self._max_bytes = int(max_buffer_s * fmt.bytes_per_second)
        self._min_bytes = int(min_speech_s * fmt.bytes_per_second)
        self._inflight: set[asyncio.Task[None]] = set()

    async def push_audio(self, data: bytes) -> None:
        if self._closed:
            return
        self._buffer.extend(data)
        # Cap memory on a caller who never stops talking: transcribe what we
        # have and keep going rather than growing without bound.
        if len(self._buffer) >= self._max_bytes:
            logger.debug("%s buffer hit %.0fs, forcing flush", self._provider, self._max_bytes / self._fmt.bytes_per_second)
            await self.flush()

    async def flush(self) -> None:
        """Transcribe what has accumulated and emit a final transcript."""
        if self._closed or len(self._buffer) < self._min_bytes:
            self._buffer.clear()
            return

        audio = bytes(self._buffer)
        self._buffer.clear()

        # Run detached so the engine's audio path is never blocked waiting on an
        # HTTP round-trip; the result arrives on the queue when it is ready.
        task = asyncio.create_task(self._run(audio), name=f"{self._provider}-transcribe")
        self._inflight.add(task)
        task.add_done_callback(self._inflight.discard)

    async def _run(self, audio: bytes) -> None:
        try:
            transcript = await self._transcribe(audio, self._fmt)
            transcript.is_final = True
            transcript.endpoint = True
            transcript.provider = self._provider
            if not transcript.is_empty:
                await self._queue.put(transcript)
        except asyncio.CancelledError:
            raise
        except ProviderError as exc:
            logger.warning("%s buffered transcription failed: %s", self._provider, exc)
        except Exception:  # noqa: BLE001
            logger.exception("%s buffered transcription crashed", self._provider)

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
        for task in list(self._inflight):
            task.cancel()
        if self._inflight:
            await asyncio.gather(*self._inflight, return_exceptions=True)
        self._buffer.clear()
        await self._queue.put(None)
