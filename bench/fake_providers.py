"""Local stand-ins for the providers an agent uses: Sarvam (STT, TTS) and Groq.

Real sockets speaking the real protocols, so the adapters do all their work
(TLS aside), with fixed delays and no cost. ``python -m bench.fake_providers``
serves them and prints the address.
"""

from __future__ import annotations

import asyncio
import base64
import json
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from functools import cache
from pathlib import Path
from typing import Any

from aiohttp import WSMsgType, web

from core.engine.audio import resample_pcm16, rms

SPEECH = (
    Path(__file__).parents[1] / "core/sim/assets/speech_16k_mono.pcm"
).read_bytes()[3_200:115_200]
#: What the fake providers "cost" in time, in seconds.
STT_SILENCE_S = 0.6  # Sarvam's trailing silence, as we configure it
STT_TRANSCRIBE_S = 0.2
LLM_TTFT_S = 0.15
TTS_TTFB_S = 0.15
SECONDS_PER_WORD = 0.32
REPLY = "We are open from nine in the morning until seven in the evening, Monday to Saturday."
KEYS = {"sarvam": "fake-sarvam-key", "groq": "fake-groq-key"}


@cache
def _speech(rate: int) -> bytes:
    return resample_pcm16(SPEECH, 16_000, rate)


def _until_they_leave(handler: Any) -> Any:
    """A call that ends mid-sentence is not an error here."""

    async def handle(request: web.Request) -> web.StreamResponse:
        try:
            return await handler(request)
        except ConnectionResetError:
            return web.Response()

    return handle


async def _stt(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    await ws.send_json({"event": "session.begin", "request_id": "fake"})
    rate = int(request.query["sample_rate"])
    voiced_s = silent_s = 0.0
    partials = 0

    async def final() -> None:
        await asyncio.sleep(STT_TRANSCRIBE_S)
        await ws.send_json(
            {"event": "transcript.final", "text": "What are your opening hours?", "language": "en-IN"}
        )

    sending: list[asyncio.Task[None]] = []
    async for msg in ws:
        if msg.type is not WSMsgType.TEXT:
            break
        event = json.loads(msg.data)
        if event["event"] == "end":
            await ws.send_json({"event": "session.end"})
            continue
        audio = base64.b64decode(event["audio"])
        seconds = len(audio) / 2 / rate
        if rms(audio) > 0.005:
            voiced_s, silent_s = voiced_s + seconds, 0.0
            if voiced_s > (partials + 1) * 0.4:
                partials += 1
                await ws.send_json({"event": "transcript.partial", "text": "What are your opening"})
        elif voiced_s:
            silent_s += seconds
            if silent_s >= STT_SILENCE_S:
                sending.append(asyncio.create_task(final()))
                voiced_s = silent_s = 0.0
                partials = 0
    return ws


async def _tts(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse()
    await ws.prepare(request)
    rate, text = 24_000, ""
    async for msg in ws:
        if msg.type is not WSMsgType.TEXT:
            break
        event = json.loads(msg.data)
        if event["type"] == "config":
            rate = int(event["data"]["speech_sample_rate"])
        elif event["type"] == "text":
            text = event["data"]["text"]
        elif event["type"] == "flush":
            await asyncio.sleep(TTS_TTFB_S)
            seconds = max(0.5, len(text.split()) * SECONDS_PER_WORD)
            pcm = _speech(rate)
            pcm = (pcm * (1 + int(seconds * rate * 2) // len(pcm)))[: int(seconds * rate) * 2]
            step = rate // 5 * 2  # 200 ms
            for at in range(0, len(pcm), step):
                audio = base64.b64encode(pcm[at : at + step]).decode()
                await ws.send_json(
                    {"type": "audio", "data": {"content_type": "audio/pcm", "audio": audio}}
                )
                await asyncio.sleep(0.04)  # five times real time
            await ws.send_json({"type": "event", "data": {"event_type": "final"}})
    return ws


async def _llm(request: web.Request) -> web.StreamResponse:
    await request.json()
    response = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
    await response.prepare(request)
    await asyncio.sleep(LLM_TTFT_S)
    for word in REPLY.split():
        chunk = {"choices": [{"delta": {"content": word + " "}}]}
        await response.write(f"data: {json.dumps(chunk)}\n\n".encode())
        await asyncio.sleep(0.005)
    await response.write(b'data: {"choices": [{"delta": {}, "finish_reason": "stop"}]}\n\n')
    await response.write(b"data: [DONE]\n\n")
    return response


def app() -> web.Application:
    application = web.Application()
    application.router.add_get("/stt", _until_they_leave(_stt))
    application.router.add_get("/tts", _until_they_leave(_tts))
    application.router.add_post("/llm/chat/completions", _until_they_leave(_llm))
    return application


async def serve(host: str = "127.0.0.1") -> tuple[web.AppRunner, str]:
    runner = web.AppRunner(app(), shutdown_timeout=0.2)
    await runner.setup()
    site = web.TCPSite(runner, host, 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    return runner, f"http://{host}:{port}"


@contextmanager
def redirected(base: str) -> Iterator[None]:
    """Send the Sarvam and Groq adapters to ``base`` instead of the real services."""
    from core.providers.llm.groq import GroqLLM
    from core.providers.stt import sarvam as stt
    from core.providers.tts import sarvam as tts

    places: list[tuple[Any, str, str]] = [
        (stt, "_WS_URL", f"{base}/stt"),
        (tts, "_WS_URL", f"{base}/tts"),
        (GroqLLM, "base_url", f"{base}/llm"),
    ]
    before = [getattr(where, name) for where, name, _ in places]
    for where, name, url in places:
        setattr(where, name, url)
    try:
        yield
    finally:
        for (where, name, _), url in zip(places, before, strict=True):
            setattr(where, name, url)


async def _main() -> None:
    _, base = await serve()
    print(base, flush=True)
    # Until whoever started this closes the pipe.
    await asyncio.to_thread(sys.stdin.read)


if __name__ == "__main__":
    asyncio.run(_main())
