"""Provider abstraction layer.

Every vendor - Deepgram, ElevenLabs, Anthropic, whoever comes next - implements
one of the three interfaces below. Nothing above this layer knows a vendor name;
the engine only ever holds a ``ProviderChain`` of these objects. Swapping a
provider is a configuration change.

Interface shape follows the brief:

    STT   start_stream() / stop_stream() / transcribe()
    TTS   synthesize() / stream()
    LLM   generate() / stream()

Two rules every implementation must honour:

1. **Fail loudly and specifically.** Raise :class:`ProviderError` (or a
   subclass) so the failover chain can distinguish "this provider is broken"
   from "this request was malformed" - only the former should trip a breaker.
2. **Never block the event loop.** All I/O is async; CPU-bound work belongs in
   a thread.
"""

from __future__ import annotations

import abc
import time
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any, Literal

from core.config.enums import Modality

# --------------------------------------------------------------------------- #
#  Errors
# --------------------------------------------------------------------------- #


class ProviderError(Exception):
    """Base class for provider failures.

    ``retryable`` drives failover: a 500 or timeout is retryable and should
    advance the chain, a 400 from a malformed request is not - retrying it on
    another provider would just fail again and burn a turn of latency.
    """

    retryable: bool = True

    def __init__(self, message: str, *, provider: str = "", status: int | None = None) -> None:
        super().__init__(message)
        self.provider = provider
        self.status = status

    def __str__(self) -> str:
        base = super().__str__()
        return f"[{self.provider}] {base}" if self.provider else base


class ProviderTimeout(ProviderError):
    """Provider exceeded its configured deadline."""


class ProviderRateLimited(ProviderError):
    """429. Retryable, but the chain should prefer advancing over retrying."""

    def __init__(self, message: str, *, provider: str = "", retry_after_s: float | None = None) -> None:
        super().__init__(message, provider=provider, status=429)
        self.retry_after_s = retry_after_s


class ProviderAuthError(ProviderError):
    """401/403 - a credential problem. Not retryable; failover is correct."""

    retryable = False


class ProviderBadRequest(ProviderError):
    """4xx caused by our own request. Not retryable on any provider."""

    retryable = False


class ProviderNotConfigured(ProviderError):
    """No credential in the vault for this provider."""

    retryable = False


# --------------------------------------------------------------------------- #
#  Audio primitives
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class AudioFormat:
    """Describes a PCM audio stream.

    The engine standardises on signed 16-bit little-endian mono internally;
    adapters convert at the edges.
    """

    sample_rate: int = 16_000
    channels: int = 1
    encoding: Literal["pcm_s16le", "mulaw", "alaw", "opus", "mp3"] = "pcm_s16le"

    @property
    def bytes_per_sample(self) -> int:
        return 1 if self.encoding in ("mulaw", "alaw") else 2

    @property
    def bytes_per_second(self) -> int:
        return self.sample_rate * self.channels * self.bytes_per_sample

    def duration_ms(self, num_bytes: int) -> float:
        bps = self.bytes_per_second
        return (num_bytes / bps) * 1000.0 if bps else 0.0


TELEPHONY_FORMAT = AudioFormat(sample_rate=8_000, channels=1, encoding="pcm_s16le")
ENGINE_FORMAT = AudioFormat(sample_rate=16_000, channels=1, encoding="pcm_s16le")


@dataclass
class AudioChunk:
    """A slice of synthesised audio."""

    data: bytes
    fmt: AudioFormat
    #: Set on the last chunk of an utterance.
    is_final: bool = False

    @property
    def duration_ms(self) -> float:
        return self.fmt.duration_ms(len(self.data))


# --------------------------------------------------------------------------- #
#  Transcription primitives
# --------------------------------------------------------------------------- #


@dataclass
class Word:
    text: str
    start_ms: float
    end_ms: float
    confidence: float = 1.0


@dataclass
class Transcript:
    """A transcription result, interim or final."""

    text: str
    is_final: bool = False
    confidence: float = 1.0
    #: Locale the provider believes was spoken - drives language switching.
    language: str | None = None
    words: list[Word] = field(default_factory=list)
    start_ms: float = 0.0
    end_ms: float = 0.0
    provider: str = ""
    #: Provider signalled end-of-utterance (Deepgram ``speech_final`` and
    #: friends). The engine trusts this over its own silence timer when present,
    #: because provider-side endpointing is generally faster.
    endpoint: bool = False

    @property
    def is_empty(self) -> bool:
        return not self.text.strip()


# --------------------------------------------------------------------------- #
#  LLM primitives
# --------------------------------------------------------------------------- #


@dataclass
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass
class Message:
    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    #: Set on ``role="tool"`` messages to link the result to its call.
    tool_call_id: str | None = None
    #: Agent turn that was cut off by a barge-in. Passed to the model so it
    #: knows the caller only heard part of it.
    interrupted: bool = False


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0
    #: Characters synthesised or transcribed - TTS/STT bill per character or
    #: per second rather than per token.
    characters: int = 0
    audio_seconds: float = 0.0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    def __add__(self, other: "Usage") -> "Usage":
        return Usage(
            prompt_tokens=self.prompt_tokens + other.prompt_tokens,
            completion_tokens=self.completion_tokens + other.completion_tokens,
            characters=self.characters + other.characters,
            audio_seconds=self.audio_seconds + other.audio_seconds,
        )


@dataclass
class LLMDelta:
    """One increment of a streaming completion."""

    text: str = ""
    tool_call: ToolCall | None = None
    finish_reason: str | None = None


@dataclass
class LLMResponse:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    finish_reason: str | None = None
    usage: Usage = field(default_factory=Usage)
    model: str = ""
    provider: str = ""


# --------------------------------------------------------------------------- #
#  Provider metadata
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Pricing:
    """Unit costs in USD, used for per-call cost attribution."""

    per_1m_input_tokens: float = 0.0
    per_1m_output_tokens: float = 0.0
    per_1k_characters: float = 0.0
    per_audio_minute: float = 0.0

    def cost(self, usage: Usage) -> float:
        return (
            usage.prompt_tokens / 1_000_000 * self.per_1m_input_tokens
            + usage.completion_tokens / 1_000_000 * self.per_1m_output_tokens
            + usage.characters / 1_000 * self.per_1k_characters
            + usage.audio_seconds / 60 * self.per_audio_minute
        )


@dataclass(frozen=True)
class ProviderInfo:
    """Static description of a provider, surfaced in the dashboard."""

    id: str
    name: str
    modality: Modality
    #: Env var names accepted as a bootstrap fallback for the credential.
    credential_keys: tuple[str, ...] = ()
    #: Name of its key in the vault, where another service already uses ``id``.
    credential_id: str = ""
    #: Model ids the dashboard offers. Free-text entry is still permitted.
    models: tuple[str, ...] = ()
    supports_streaming: bool = True
    #: STT only - can transcribe from a live socket rather than whole files.
    supports_realtime: bool = False
    #: STT only - can report which language was spoken.
    supports_language_detection: bool = False
    #: LLM only - supports function/tool calling.
    supports_tools: bool = False
    #: TTS only - exposes a voice catalogue.
    supports_voice_listing: bool = False
    pricing: dict[str, Pricing] = field(default_factory=dict)
    docs_url: str = ""

    def pricing_for(self, model: str | None) -> Pricing:
        if model and model in self.pricing:
            return self.pricing[model]
        return self.pricing.get("default", Pricing())


@dataclass(frozen=True)
class Voice:
    """An entry in a TTS provider's voice catalogue."""

    id: str
    name: str
    provider: str
    languages: tuple[str, ...] = ()
    gender: str | None = None
    accent: str | None = None
    description: str = ""
    preview_url: str | None = None


# --------------------------------------------------------------------------- #
#  Base provider
# --------------------------------------------------------------------------- #


class BaseProvider(abc.ABC):
    """Common lifecycle for every provider adapter."""

    info: ProviderInfo
    #: Options kept with the key, for the owner alone to set. Not secret; workers get them too.
    stored_options: tuple[str, ...] = ()

    @classmethod
    def clean_options(cls, options: dict[str, Any]) -> dict[str, Any]:
        """Options to store with the key. Raises ValueError, in words for the owner."""
        return options

    @classmethod
    def models_of(cls, options: dict[str, Any]) -> list[str]:
        return list(cls.info.models)

    @classmethod
    def price(cls, model: str | None, options: dict[str, Any]) -> Pricing:
        """``options``: those stored with the key."""
        return cls.info.pricing_for(model)

    def __init__(self, *, credential: str | None = None, model: str | None = None, **options: Any) -> None:
        self.credential = credential
        self.model = model or (self.info.models[0] if self.info.models else None)
        self.options = options
        self._closed = False

    @property
    def id(self) -> str:
        return self.info.id

    def require_credential(self) -> str:
        if not self.credential:
            raise ProviderNotConfigured(
                f"no API credential configured for '{self.info.name}'", provider=self.id
            )
        return self.credential

    async def health_check(self) -> bool:
        """Cheap liveness probe. Default: do we even have a credential?

        Providers override this with a real ping where one is cheap.
        """
        return bool(self.credential)

    async def aclose(self) -> None:
        """Release sockets/sessions. Idempotent."""
        self._closed = True

    async def __aenter__(self) -> "BaseProvider":
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.aclose()


# --------------------------------------------------------------------------- #
#  STT
# --------------------------------------------------------------------------- #


class STTStream(abc.ABC):
    """A live transcription socket.

    Usage::

        stream = await provider.start_stream(language="zh-CN")
        async for transcript in stream:
            ...
        # concurrently: await stream.push_audio(pcm)
        await stream.stop_stream()
    """

    @abc.abstractmethod
    async def push_audio(self, data: bytes) -> None:
        """Feed PCM audio. Must not block on network I/O."""

    @abc.abstractmethod
    def __aiter__(self) -> AsyncIterator[Transcript]:
        """Yield interim and final transcripts as they arrive."""

    async def flush(self) -> None:
        """Ask the provider to finalise what it has buffered."""

    @abc.abstractmethod
    async def stop_stream(self) -> None:
        """Close the socket. Idempotent."""


class STTProvider(BaseProvider):
    """Speech-to-text."""

    @abc.abstractmethod
    async def start_stream(
        self,
        *,
        language: str | None = None,
        sample_rate: int = 16_000,
        detect_language: bool = False,
        candidates: list[str] | None = None,
    ) -> STTStream:
        """Open a realtime transcription stream."""

    @abc.abstractmethod
    async def transcribe(
        self,
        audio: bytes,
        *,
        fmt: AudioFormat = ENGINE_FORMAT,
        language: str | None = None,
        detect_language: bool = False,
    ) -> Transcript:
        """One-shot transcription of a complete audio buffer.

        Also used as the fallback path for providers without a realtime API:
        the engine buffers a turn and transcribes it on endpoint.
        """


# --------------------------------------------------------------------------- #
#  TTS
# --------------------------------------------------------------------------- #


class TTSProvider(BaseProvider):
    """Text-to-speech."""

    @abc.abstractmethod
    async def synthesize(
        self,
        text: str,
        *,
        voice: "VoiceSettings | None" = None,
        language: str | None = None,
    ) -> AudioChunk:
        """Render ``text`` to a single audio buffer."""

    @abc.abstractmethod
    def stream(
        self,
        text: str,
        *,
        voice: "VoiceSettings | None" = None,
        language: str | None = None,
    ) -> AsyncIterator[AudioChunk]:
        """Render ``text``, yielding audio as it is produced.

        Implementations that have no streaming API should yield the result of
        :meth:`synthesize` as a single chunk - correct, just higher latency.
        """

    async def list_voices(self, language: str | None = None) -> list[Voice]:
        """Voice catalogue. Empty when the provider has no listing API."""
        return []


@dataclass
class VoiceSettings:
    """Normalised synthesis knobs, mapped per-provider.

    The dashboard shows one set of sliders; each adapter translates them onto
    whatever its vendor actually accepts.
    """

    voice_id: str | None = None
    speed: float = 1.0
    stability: float = 0.5
    similarity: float = 0.75
    expressiveness: float = 0.5
    temperature: float = 0.6
    sample_rate: int = 24_000

    @classmethod
    def from_config(cls, cfg: Any) -> "VoiceSettings":
        """Build from a :class:`core.config.schemas.VoiceConfig`."""
        return cls(
            voice_id=cfg.voice_id,
            speed=cfg.speed,
            stability=cfg.stability,
            similarity=cfg.similarity,
            expressiveness=cfg.expressiveness,
            temperature=cfg.temperature,
            sample_rate=cfg.sample_rate,
        )


# --------------------------------------------------------------------------- #
#  LLM
# --------------------------------------------------------------------------- #


class LLMProvider(BaseProvider):
    """Large language model."""

    #: ``generate`` takes ``response_format={"type": "json_object"}``.
    supports_json_mode: bool = False

    @abc.abstractmethod
    async def generate(
        self,
        messages: list[Message],
        *,
        temperature: float = 0.7,
        max_tokens: int = 250,
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        """Non-streaming completion."""

    @abc.abstractmethod
    def stream(
        self,
        messages: list[Message],
        *,
        temperature: float = 0.7,
        max_tokens: int = 250,
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[LLMDelta]:
        """Token-streaming completion.

        Streaming is what makes the agent feel fast: the engine starts
        synthesising the first sentence before the model has finished writing
        the rest.
        """


# --------------------------------------------------------------------------- #
#  Instrumentation helper
# --------------------------------------------------------------------------- #


class Stopwatch:
    """Millisecond timer used for the latency figures shown in monitoring."""

    __slots__ = ("_start", "_laps")

    def __init__(self) -> None:
        self._start = time.perf_counter()
        self._laps: dict[str, float] = {}

    def lap(self, name: str) -> float:
        elapsed = self.elapsed_ms
        self._laps[name] = elapsed
        return elapsed

    @property
    def elapsed_ms(self) -> float:
        return (time.perf_counter() - self._start) * 1000.0

    @property
    def laps(self) -> dict[str, float]:
        return dict(self._laps)

    def reset(self) -> None:
        self._start = time.perf_counter()
        self._laps.clear()
