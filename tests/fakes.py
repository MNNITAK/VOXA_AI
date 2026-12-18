"""In-memory provider doubles.

These let the whole engine run - turn detection, barge-in, failover, tool calls,
cost accounting - with no network and no API keys, which is what makes the loop
testable in CI and debuggable on a laptop.
"""

from __future__ import annotations

import asyncio
import math
import pathlib
import struct
from collections.abc import AsyncIterator
from typing import Any

from core.config.enums import LLMProviderId, Modality, STTProviderId, TTSProviderId
from core.providers.base import (
    ENGINE_FORMAT,
    AudioChunk,
    AudioFormat,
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
    Voice,
    VoiceSettings,
)
from core.providers.registry import register


# --------------------------------------------------------------------------- #
#  Audio helpers
# --------------------------------------------------------------------------- #


#: Four seconds of a real speaker, 16 kHz s16le. See tests/fixtures/README.md.
_SPEECH_PCM = (pathlib.Path(__file__).parent / "fixtures" / "speech_16k_mono.pcm").read_bytes()


def speech(duration_ms: float, *, sample_rate: int = 16_000) -> bytes:
    """Audio a speech detector will actually accept as speech.

    ``tone`` no longer serves for this. The engine runs Silero, which is asked
    "does this sound like a human talking?" rather than "is this loud?" - and a
    300 Hz sine correctly scores near zero. Any test that needs the VAD to fire
    needs real speech; a test that only needs energy on the line can keep using
    a tone.

    Looped if more is asked for than the recording holds.
    """
    if sample_rate != 16_000:
        raise ValueError(f"the speech fixture is 16 kHz; got {sample_rate}")
    want = int(sample_rate * duration_ms / 1000) * 2
    reps = -(-want // len(_SPEECH_PCM))
    return (_SPEECH_PCM * reps)[:want]


def tone(duration_ms: float, *, sample_rate: int = 16_000, amplitude: float = 0.35) -> bytes:
    """A 300 Hz sine: energy on the line, but not speech.

    Kept deliberately. It is now the *negative* case - what a neural VAD must
    not mistake for a caller.
    """
    count = int(sample_rate * duration_ms / 1000)
    peak = int(amplitude * 32_767)
    return b"".join(
        struct.pack("<h", int(peak * math.sin(2 * math.pi * 300 * i / sample_rate)))
        for i in range(count)
    )


def quiet(duration_ms: float, *, sample_rate: int = 16_000) -> bytes:
    """Near-silence with a little dither, as a real line would have."""
    count = int(sample_rate * duration_ms / 1000)
    return b"".join(struct.pack("<h", (i % 7) - 3) for i in range(count))


# --------------------------------------------------------------------------- #
#  STT
# --------------------------------------------------------------------------- #


class FakeSTTStream(STTStream):
    """Emits scripted transcripts on demand rather than from audio."""

    def __init__(self, provider: str) -> None:
        self._provider = provider
        self._queue: asyncio.Queue[Transcript | None] = asyncio.Queue()
        self.pushed_bytes = 0
        self.closed = False

    async def push_audio(self, data: bytes) -> None:
        if self.closed:
            raise ProviderError("stream closed", provider=self._provider)
        self.pushed_bytes += len(data)

    def inject(self, text: str, *, final: bool = True, endpoint: bool = True, language: str | None = None) -> None:
        """Test hook: pretend the caller said ``text``."""
        self._queue.put_nowait(
            Transcript(
                text=text,
                is_final=final,
                endpoint=endpoint,
                confidence=0.95,
                language=language,
                provider=self._provider,
            )
        )

    async def __aiter__(self) -> AsyncIterator[Transcript]:  # type: ignore[override]
        while True:
            item = await self._queue.get()
            if item is None:
                return
            yield item

    async def stop_stream(self) -> None:
        self.closed = True
        await self._queue.put(None)


@register
class FakeSTT(STTProvider):
    info = ProviderInfo(
        id="fake_stt",
        name="Fake STT",
        modality=Modality.STT,
        models=("fake-1",),
        supports_realtime=True,
        pricing={"default": Pricing(per_audio_minute=0.001)},
    )

    #: Set to raise on ``start_stream`` - used to exercise failover.
    fail: bool = False
    #: Most recently created stream, so a test can inject transcripts.
    last_stream: FakeSTTStream | None = None

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(credential=kwargs.pop("credential", "test"), **kwargs)

    async def start_stream(self, **kwargs: Any) -> STTStream:
        if type(self).fail:
            raise ProviderError("simulated STT outage", provider=self.id)
        stream = FakeSTTStream(self.id)
        type(self).last_stream = stream
        return stream

    async def transcribe(self, audio: bytes, **kwargs: Any) -> Transcript:
        return Transcript(text="fake transcript", is_final=True, provider=self.id)


@register
class BackupSTT(FakeSTT):
    info = ProviderInfo(
        id="backup_stt",
        name="Backup STT",
        modality=Modality.STT,
        models=("fake-1",),
        supports_realtime=True,
        pricing={"default": Pricing(per_audio_minute=0.002)},
    )
    fail = False
    last_stream: FakeSTTStream | None = None


# --------------------------------------------------------------------------- #
#  TTS
# --------------------------------------------------------------------------- #


@register
class FakeTTS(TTSProvider):
    info = ProviderInfo(
        id="fake_tts",
        name="Fake TTS",
        modality=Modality.TTS,
        models=("fake-voice",),
        supports_streaming=True,
        pricing={"default": Pricing(per_1k_characters=0.01)},
    )

    fail: bool = False
    #: Every text this provider was asked to speak.
    spoken: list[str] = []
    #: The language each of those was requested in, in the same order.
    spoken_languages: list[str | None] = []
    #: Artificial delay per chunk, for exercising barge-in mid-utterance.
    chunk_delay_s: float = 0.0

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(credential=kwargs.pop("credential", "test"), **kwargs)

    async def synthesize(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AudioChunk:
        if type(self).fail:
            raise ProviderError("simulated TTS outage", provider=self.id)
        type(self).spoken.append(text)
        rate = voice.sample_rate if voice else 24_000
        # ~60ms of audio per character keeps durations realistic.
        return AudioChunk(
            data=tone(len(text) * 60, sample_rate=rate),
            fmt=AudioFormat(sample_rate=rate),
            is_final=True,
        )

    async def stream(
        self, text: str, *, voice: VoiceSettings | None = None, language: str | None = None
    ) -> AsyncIterator[AudioChunk]:
        if type(self).fail:
            raise ProviderError("simulated TTS outage", provider=self.id)
        type(self).spoken.append(text)
        type(self).spoken_languages.append(language)
        rate = voice.sample_rate if voice else 24_000
        fmt = AudioFormat(sample_rate=rate)

        # Emit in 100 ms slices so a test can interrupt partway through.
        total_ms = max(200, len(text) * 60)
        emitted = 0.0
        while emitted < total_ms:
            slice_ms = min(100.0, total_ms - emitted)
            if type(self).chunk_delay_s:
                await asyncio.sleep(type(self).chunk_delay_s)
            yield AudioChunk(data=tone(slice_ms, sample_rate=rate), fmt=fmt)
            emitted += slice_ms
        yield AudioChunk(data=b"", fmt=fmt, is_final=True)

    async def list_voices(self, language: str | None = None) -> list[Voice]:
        return [Voice(id="fake-voice", name="Fake", provider=self.id)]


@register
class BackupTTS(FakeTTS):
    info = ProviderInfo(
        id="backup_tts",
        name="Backup TTS",
        modality=Modality.TTS,
        models=("fake-voice",),
        supports_streaming=True,
        pricing={"default": Pricing(per_1k_characters=0.02)},
    )
    fail = False
    spoken: list[str] = []
    chunk_delay_s = 0.0


# --------------------------------------------------------------------------- #
#  LLM
# --------------------------------------------------------------------------- #


@register
class FakeLLM(LLMProvider):
    info = ProviderInfo(
        id="fake_llm",
        name="Fake LLM",
        modality=Modality.LLM,
        models=("fake-model",),
        supports_streaming=True,
        supports_tools=True,
        pricing={"default": Pricing(per_1m_input_tokens=1.0, per_1m_output_tokens=2.0)},
    )

    fail: bool = False
    #: Replies served in order; the last one repeats once exhausted.
    replies: list[str] = ["Sure, I can help with that. What would you like to book?"]
    #: Tool calls to emit on the next generation, then cleared.
    next_tool_calls: list[ToolCall] = []
    calls: int = 0
    #: Delay before the first token, for TTFT assertions.
    ttft_s: float = 0.0
    #: The messages of the most recent streamed generation.
    last_messages: list[Message] = []

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(credential=kwargs.pop("credential", "test"), **kwargs)

    def _next_reply(self) -> str:
        cls = type(self)
        index = min(cls.calls, len(cls.replies) - 1)
        cls.calls += 1
        return cls.replies[index] if cls.replies else ""

    async def generate(self, messages: list[Message], **kwargs: Any) -> LLMResponse:
        if type(self).fail:
            raise ProviderError("simulated LLM outage", provider=self.id)
        return LLMResponse(
            text=self._next_reply(),
            usage=Usage(prompt_tokens=100, completion_tokens=20),
            model=self.model or "fake-model",
            provider=self.id,
        )

    async def stream(self, messages: list[Message], **kwargs: Any) -> AsyncIterator[LLMDelta]:
        if type(self).fail:
            raise ProviderError("simulated LLM outage", provider=self.id)
        type(self).last_messages = list(messages)
        if type(self).ttft_s:
            await asyncio.sleep(type(self).ttft_s)

        cls = type(self)
        if cls.next_tool_calls:
            calls, cls.next_tool_calls = cls.next_tool_calls, []
            for call in calls:
                yield LLMDelta(tool_call=call)
            yield LLMDelta(finish_reason="tool_calls")
            return

        for word in self._next_reply().split(" "):
            yield LLMDelta(text=word + " ")
        yield LLMDelta(finish_reason="stop")


@register
class BackupLLM(FakeLLM):
    info = ProviderInfo(
        id="backup_llm",
        name="Backup LLM",
        modality=Modality.LLM,
        models=("fake-model",),
        supports_streaming=True,
        supports_tools=True,
        pricing={"default": Pricing(per_1m_input_tokens=2.0, per_1m_output_tokens=4.0)},
    )
    fail = False
    replies = ["This is the backup model speaking."]
    next_tool_calls: list[ToolCall] = []
    calls = 0
    ttft_s = 0.0


def reset_fakes() -> None:
    """Clear all class-level state between tests."""
    for cls in (FakeSTT, BackupSTT):
        cls.fail = False
        cls.last_stream = None
    for cls in (FakeTTS, BackupTTS):
        cls.fail = False
        cls.spoken = []
        cls.spoken_languages = []
        cls.chunk_delay_s = 0.0
    for cls in (FakeLLM, BackupLLM):
        cls.fail = False
        cls.calls = 0
        cls.next_tool_calls = []
        cls.ttft_s = 0.0
        cls.last_messages = []
    FakeLLM.replies = ["Sure, I can help with that. What would you like to book?"]
    BackupLLM.replies = ["This is the backup model speaking."]
