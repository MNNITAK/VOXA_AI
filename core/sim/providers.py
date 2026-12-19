"""In-memory STT, TTS and LLM providers bound to a :class:`~core.sim.line.SimLine`.

Importing this module registers ``sim_*`` provider ids. Nothing in the control
plane or the worker imports it, so they do not exist in production.
"""

from __future__ import annotations

import asyncio
import itertools
from collections.abc import AsyncIterator
from typing import Any

from core.config.enums import Modality
from core.config.schemas import AgentConfig, ProviderChain, ProviderLink
from core.providers.base import (
    AudioChunk,
    AudioFormat,
    BaseProvider,
    LLMDelta,
    LLMProvider,
    LLMResponse,
    Message,
    Pricing,
    ProviderError,
    ProviderInfo,
    STTProvider,
    STTStream,
    ToolCall,
    Transcript,
    TTSProvider,
    Usage,
    VoiceSettings,
)
from core.providers.registry import DictCredentialResolver, register
from core.sim.line import SECONDS_PER_WORD, STT_IDLE_LIMIT_S, SimLine, get_line

_tool_ids = itertools.count(1)


class _OnLine(BaseProvider):
    """Finds its call through ``options['line']`` and honours ``line.down``."""

    @property
    def line(self) -> SimLine:
        return get_line(self.options["line"])

    def _check_up(self) -> SimLine:
        line = self.line
        if self.id in line.down:
            raise ProviderError("simulated outage", provider=self.id)
        return line


class SimSTTStream(STTStream):
    """Closes itself, without a word, when no audio arrives for ``STT_IDLE_LIMIT_S``."""

    def __init__(self, provider: str, line: SimLine) -> None:
        self.provider = provider
        self.audio_bytes = 0
        self.closed = False
        self._line = line
        self._queue: asyncio.Queue[Transcript | None] = asyncio.Queue()
        self._fed_at = asyncio.get_running_loop().time()
        self._watch_idle()

    def _watch_idle(self) -> None:
        loop = asyncio.get_running_loop()
        left = self._fed_at + STT_IDLE_LIMIT_S - loop.time()
        if left <= 1e-6:
            self.drop()
        else:
            self._timer = loop.call_later(left, self._watch_idle)

    def drop(self) -> None:
        """The provider closes the socket."""
        self.closed = True
        self._timer.cancel()
        self._queue.put_nowait(None)

    def emit(self, transcript: Transcript) -> None:
        self._queue.put_nowait(transcript)

    async def push_audio(self, data: bytes) -> None:
        if self.closed:
            return  # like the real adapters
        self._fed_at = asyncio.get_running_loop().time()
        self.audio_bytes += len(data)
        self._line.stt_received(data)

    async def __aiter__(self) -> AsyncIterator[Transcript]:  # type: ignore[override]
        while (item := await self._queue.get()) is not None:
            yield item

    async def stop_stream(self) -> None:
        if not self.closed:
            self.drop()


@register
class SimSTT(_OnLine, STTProvider):
    info = ProviderInfo(
        id="sim_stt", name="Simulated STT", modality=Modality.STT, supports_realtime=True,
        pricing={"default": Pricing(per_audio_minute=0.005)},
    )

    async def start_stream(self, **_: Any) -> STTStream:
        line = self._check_up()
        if line.latency.stt_connect_s:
            await asyncio.sleep(line.latency.stt_connect_s)
        stream = SimSTTStream(self.id, line)
        line.stt_opened(stream)
        return stream

    async def transcribe(self, audio: bytes, **_: Any) -> Transcript:
        raise ProviderError("simulated STT is streaming only", provider=self.id)


@register
class SimTTS(_OnLine, TTSProvider):
    info = ProviderInfo(
        id="sim_tts", name="Simulated TTS", modality=Modality.TTS,
        pricing={"default": Pricing(per_1k_characters=0.015)},
    )

    async def stream(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AsyncIterator[AudioChunk]:
        line = self._check_up()
        line.spoken.append((self.id, text, language))
        await asyncio.sleep(line.latency.tts_ttfb_s)
        fmt = AudioFormat(sample_rate=voice.sample_rate if voice else 24_000)
        frames = max(5, round(len(text.split()) * SECONDS_PER_WORD / 0.1))
        chunk = bytes(int(fmt.bytes_per_second * 0.1))
        for index in range(frames):
            if index:
                await asyncio.sleep(0.1 / line.latency.tts_speed)
            yield AudioChunk(data=chunk, fmt=fmt)
        yield AudioChunk(data=b"", fmt=fmt, is_final=True)

    async def synthesize(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AudioChunk:
        data = b"".join([c.data async for c in self.stream(text, voice=voice, language=language)])
        return AudioChunk(
            data=data, fmt=AudioFormat(sample_rate=voice.sample_rate if voice else 24_000), is_final=True
        )


@register
class SimLLM(_OnLine, LLMProvider):
    info = ProviderInfo(
        id="sim_llm", name="Simulated LLM", modality=Modality.LLM, supports_tools=True,
        pricing={"default": Pricing(per_1m_input_tokens=0.1, per_1m_output_tokens=0.4)},
    )

    async def stream(
        self, messages: list[Message], *, tools: list[dict[str, Any]] | None = None, **_: Any
    ) -> AsyncIterator[LLMDelta]:
        line = self._check_up()
        await asyncio.sleep(line.latency.llm_ttft_s)
        reply = await line.brain.reply(messages, tools)
        for word in reply.text.split():
            yield LLMDelta(text=word + " ")
        for name, arguments in reply.tools:
            yield LLMDelta(tool_call=ToolCall(id=f"sim-{next(_tool_ids)}", name=name, arguments=dict(arguments)))
        yield LLMDelta(finish_reason="tool_calls" if reply.tools else "stop")

    async def generate(self, messages: list[Message], **_: Any) -> LLMResponse:
        line = self._check_up()
        text = await line.brain.analyse(messages)
        return LLMResponse(
            text=text, provider=self.id, model="sim",
            usage=Usage(
                prompt_tokens=sum(len(m.content) for m in messages) // 4,
                completion_tokens=len(text) // 4,
            ),
        )


def _backup(cls: type[BaseProvider]) -> None:
    info = cls.info
    name = f"{cls.__name__}Backup"
    register(
        type(name, (cls,), {
            "__module__": __name__,
            "info": ProviderInfo(
                id=f"{info.id}_backup", name=f"{info.name} (backup)", modality=info.modality,
                supports_realtime=info.supports_realtime, supports_tools=info.supports_tools,
                pricing=info.pricing,
            ),
        })
    )


for _cls in (SimSTT, SimTTS, SimLLM):
    _backup(_cls)

_IDS = [f"sim_{m}{suffix}" for m in ("stt", "tts", "llm") for suffix in ("", "_backup")]
SIM_CREDENTIALS = DictCredentialResolver({provider: "sim" for provider in _IDS})


def with_sim_providers(config: AgentConfig, line_key: str) -> AgentConfig:
    """``config`` with every chain replaced by a simulated primary and backup.

    The model id carries the call id, which gives each call its own circuit
    breakers: an outage in one simulated call never benches another's provider.
    """

    def chain(modality: str) -> ProviderChain:
        return ProviderChain(
            links=[
                ProviderLink(provider=provider, model=f"sim:{line_key}", options={"line": line_key})
                for provider in (f"sim_{modality}", f"sim_{modality}_backup")
            ]
        )

    return config.model_copy(
        deep=True, update={"stt": chain("stt"), "tts": chain("tts"), "llm": chain("llm")}
    )


__all__ = ["SIM_CREDENTIALS", "SimLLM", "SimSTT", "SimSTTStream", "SimTTS", "with_sim_providers"]
