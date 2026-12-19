"""AssemblyAI speech-to-text (Universal-Streaming v3).

A genuine realtime alternative to Deepgram, which makes it the most useful
first-fallback for English: if Deepgram has an outage the caller experiences no
change in interaction latency, only a different transcriber.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlencode

import aiohttp

from core.config.enums import Modality, STTProviderId
from core.providers.base import (
    ENGINE_FORMAT,
    AudioFormat,
    Pricing,
    ProviderError,
    ProviderInfo,
    STTProvider,
    STTStream,
    Transcript,
    Word,
)
from core.providers.http import HTTPClient, path_segment
from core.providers.registry import register
from core.providers.stt.buffered import BufferedSTTStream

logger = logging.getLogger(__name__)

_WS_URL = "wss://streaming.assemblyai.com/v3/ws"
_REST_URL = "https://api.assemblyai.com/v2"


class AssemblyAIStream(STTStream):
    def __init__(self, ws: aiohttp.ClientWebSocketResponse, provider: str) -> None:
        self._ws = ws
        self._provider = provider
        self._queue: asyncio.Queue[Transcript | None] = asyncio.Queue()
        self._closed = False
        self._reader = asyncio.create_task(self._read_loop(), name="assemblyai-stt-reader")

    async def _read_loop(self) -> None:
        try:
            async for msg in self._ws:
                if msg.type != aiohttp.WSMsgType.TEXT:
                    if msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
                        break
                    continue
                payload = json.loads(msg.data)
                if payload.get("type") == "Turn":
                    self._handle_turn(payload)
                elif payload.get("type") == "Error":
                    logger.warning("assemblyai error frame: %s", payload.get("error"))
                    break
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("assemblyai reader failed")
        finally:
            await self._queue.put(None)

    def _handle_turn(self, payload: dict[str, Any]) -> None:
        text = (payload.get("transcript") or "").strip()
        if not text:
            return
        formatted = bool(payload.get("turn_is_formatted"))
        end_of_turn = bool(payload.get("end_of_turn"))
        words = [
            Word(
                text=w.get("text", ""),
                start_ms=float(w.get("start", 0)),
                end_ms=float(w.get("end", 0)),
                confidence=float(w.get("confidence", 1.0)),
            )
            for w in (payload.get("words") or [])
        ]
        self._queue.put_nowait(
            Transcript(
                text=text,
                # Only the formatted end-of-turn frame is authoritative; the
                # unformatted one lacks punctuation and casing.
                is_final=end_of_turn and formatted,
                confidence=float(payload.get("end_of_turn_confidence", 1.0)),
                words=words,
                provider=self._provider,
                endpoint=end_of_turn,
            )
        )

    async def push_audio(self, data: bytes) -> None:
        if self._closed or self._ws.closed:
            return
        try:
            await self._ws.send_bytes(data)
        except (ConnectionResetError, aiohttp.ClientError) as exc:
            self._closed = True
            raise ProviderError(f"audio send failed: {exc}", provider=self._provider) from exc

    async def flush(self) -> None:
        if not self._closed and not self._ws.closed:
            try:
                await self._ws.send_str(json.dumps({"type": "ForceEndpoint"}))
            except Exception:  # noqa: BLE001
                logger.debug("assemblyai force-endpoint failed", exc_info=True)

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
                await self._ws.send_str(json.dumps({"type": "Terminate"}))
                await asyncio.wait_for(self._ws.close(), timeout=2.0)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            logger.debug("assemblyai close was not graceful", exc_info=True)
        finally:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
            await self._queue.put(None)


@register
class AssemblyAISTT(STTProvider):
    info = ProviderInfo(
        id=STTProviderId.ASSEMBLYAI,
        name="AssemblyAI",
        modality=Modality.STT,
        credential_keys=("ASSEMBLYAI_API_KEY",),
        models=("universal-streaming", "best", "nano"),
        supports_streaming=True,
        supports_realtime=True,
        supports_language_detection=True,
        pricing={"default": Pricing(per_audio_minute=0.0025)},
        docs_url="https://www.assemblyai.com/docs/speech-to-text/universal-streaming",
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._http = HTTPClient(self.id, base_url=_REST_URL, total_timeout_s=60.0)

    async def start_stream(
        self,
        *,
        language: str | None = None,
        sample_rate: int = 16_000,
        detect_language: bool = False,
        candidates: list[str] | None = None,
    ) -> STTStream:
        key = self.require_credential()
        query = {
            "sample_rate": str(sample_rate),
            "encoding": "pcm_s16le",
            "format_turns": "true",
            "end_of_turn_confidence_threshold": str(self.options.get("eot_confidence", 0.7)),
            "min_end_of_turn_silence_when_confident": str(self.options.get("min_eot_silence_ms", 400)),
        }
        ws = await self._http.ws_connect(
            f"{_WS_URL}?{urlencode(query)}", headers={"Authorization": key}, heartbeat=15.0
        )
        logger.info("assemblyai stream open (sr=%d)", sample_rate)
        return AssemblyAIStream(ws, self.id)

    async def transcribe(
        self,
        audio: bytes,
        *,
        fmt: AudioFormat = ENGINE_FORMAT,
        language: str | None = None,
        detect_language: bool = False,
    ) -> Transcript:
        """Batch path: upload, submit, poll.

        Only used if something places AssemblyAI where a one-shot call is
        needed; the realtime socket is the normal path.
        """
        key = self.require_credential()
        from core.providers.stt.openai import pcm_to_wav

        upload = await self._http.post_bytes(
            "/upload",
            data=pcm_to_wav(audio, fmt),
            headers={"Authorization": key, "Content-Type": "application/octet-stream"},
        )
        audio_url = json.loads(upload).get("upload_url")

        payload: dict[str, Any] = {"audio_url": audio_url, "punctuate": True}
        if detect_language:
            payload["language_detection"] = True
        elif language:
            payload["language_code"] = language.split("-")[0]

        job = await self._http.post_json("/transcript", payload, headers={"Authorization": key})
        job_id = path_segment(job.get("id"), what="transcript id", provider=self.id)

        for _ in range(60):  # ~30s ceiling; the chain timeout will fire first
            await asyncio.sleep(0.5)
            result = await self._http.get_json(f"/transcript/{job_id}", headers={"Authorization": key})
            status = result.get("status")
            if status == "completed":
                return Transcript(
                    text=(result.get("text") or "").strip(),
                    is_final=True,
                    confidence=float(result.get("confidence") or 1.0),
                    language=result.get("language_code"),
                    provider=self.id,
                    endpoint=True,
                )
            if status == "error":
                raise ProviderError(result.get("error", "transcription failed"), provider=self.id)

        raise ProviderError("transcription did not complete in time", provider=self.id)

    async def aclose(self) -> None:
        await self._http.aclose()
        await super().aclose()
