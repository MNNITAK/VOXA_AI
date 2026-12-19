"""One simulated phone line: what the caller, the fake providers and the media pump share.

The caller speaks *text*. The line turns it into what the engine would really
receive: 20 ms frames of recorded speech for as long as the sentence lasts, and
transcripts that trail the audio the way a streaming STT provider's do.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from core.providers.base import Transcript

if TYPE_CHECKING:
    from core.sim.agent import AgentBrain
    from core.sim.providers import SimSTTStream

FRAME_S = 0.02
FRAME_BYTES = 640  # 20 ms, 16 kHz, s16le mono

#: A real voice, because Silero rejects synthetic tones. Leading and trailing
#: silence is trimmed so that "speaking" means speaking.
_SPEECH = (Path(__file__).parent / "assets" / "speech_16k_mono.pcm").read_bytes()[3_200:115_200]
_SPEECH_FRAMES = [_SPEECH[i : i + FRAME_BYTES] for i in range(0, len(_SPEECH), FRAME_BYTES)]
#: Near-silence with a little dither, as a real line has.
_QUIET_FRAME = b"".join(((i % 7) - 3).to_bytes(2, "little", signed=True) for i in range(320))

_FAINT_FRAME = b"".join(((i % 9) - 4).to_bytes(2, "little", signed=True) for i in range(320))

#: Conversational speed, per whitespace-separated word.
SECONDS_PER_WORD = 0.32
MIN_UTTERANCE_S = 0.5


@dataclass
class Latency:
    """Modelled provider delays, in seconds. Mutable mid-call."""

    #: End of speech to the final transcript.
    stt_final_s: float = 0.3
    #: Opening the transcription socket.
    stt_connect_s: float = 0.0
    #: How far interim transcripts trail the audio, and how often they come.
    stt_interim_s: float = 0.3
    llm_ttft_s: float = 0.25
    tts_ttfb_s: float = 0.15
    #: Rendering speed as a multiple of real time. Real providers run well above 1.
    tts_speed: float = 4.0


#: A transcription socket that gets no audio for this long is closed by the
#: provider, as Deepgram's is.
STT_IDLE_LIMIT_S = 10.0


@dataclass
class Utterance:
    """What the caller said, in frames: only what reaches STT is transcribed."""

    spoken: int = 0
    heard: int = 0

    def received(self, words: list[str]) -> list[str]:
        """The words STT can know. Audio that never arrived is taken from the start."""
        if not self.heard:
            return []
        missing = 1 - min(1.0, self.heard / self.spoken)
        return words[round(missing * len(words)) :]


@dataclass(frozen=True)
class SipDTMF:
    """Same shape as ``livekit.rtc.SipDTMF``, so worker handlers run unchanged."""

    code: int
    digit: str
    participant: Any = None


_DTMF_CODES = {**{str(d): d for d in range(10)}, "*": 10, "#": 11, "A": 12, "B": 13, "C": 14, "D": 15}


@dataclass
class SimLine:
    key: str
    brain: AgentBrain
    latency: Latency = field(default_factory=Latency)
    #: Provider ids currently failing (``sim_llm``), for failover tests.
    down: set[str] = field(default_factory=set)

    speaking: bool = False
    #: Another voice on the line: the voice detector hears it, STT does not.
    background: bool = False
    #: The caller is too quiet for the voice detector, though not for STT.
    faint: bool = False
    stt: SimSTTStream | None = None
    #: ``(provider, text, language)`` for every sentence sent to TTS.
    spoken: list[tuple[str, str, str | None]] = field(default_factory=list)
    #: Every digit pressed, in order.
    dtmf: str = ""
    transfers: list[str] = field(default_factory=list)
    #: Caller stopped talking → first agent audio, per exchange.
    response_gaps_ms: list[float] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.hung_up = asyncio.Event()
        self._utterance = Utterance()
        #: Finals that came due while no STT stream was open.
        self._waiting: list[tuple[str, str | None, Utterance]] = []
        self._frame = 0
        self._handlers: dict[str, list[Callable[..., Any]]] = {}
        self._quiet_since: float | None = None
        self._background: set[asyncio.Task[Any]] = set()

    # -- audio -------------------------------------------------------------

    def next_frame(self) -> bytes:
        if not self.speaking:
            if self.background:
                self._frame += 1
                return _SPEECH_FRAMES[self._frame % len(_SPEECH_FRAMES)]
            return _QUIET_FRAME
        frame = _SPEECH_FRAMES[self._frame % len(_SPEECH_FRAMES)]
        self._frame += 1
        self._utterance.spoken += any(frame)  # the recording has digital silence in it
        if self.faint and not self.background:
            return _FAINT_FRAME if any(frame) else frame
        return frame

    def stt_received(self, data: bytes) -> None:
        for at in range(0, len(data), FRAME_BYTES):
            frame = data[at : at + FRAME_BYTES]
            if frame != _QUIET_FRAME and any(frame):
                self._utterance.heard += 1

    def stt_opened(self, stream: SimSTTStream) -> None:
        self.stt = stream
        if self._waiting:
            asyncio.get_running_loop().call_later(self.latency.stt_final_s, self._catch_up)

    def _catch_up(self) -> None:
        waiting, self._waiting = self._waiting, []
        for text, language, utterance in waiting:
            self._transcribe(text, language, utterance, final=True)

    def on_agent_audio(self) -> None:
        """The pump delivered agent audio to the caller's ear."""
        if self._quiet_since is not None and not self.speaking:
            gap = asyncio.get_running_loop().time() - self._quiet_since
            self.response_gaps_ms.append(round(gap * 1000, 3))
            self._quiet_since = None

    async def say(self, text: str, *, language: str | None = None) -> None:
        """Speak ``text``; returns once the final transcript has been sent."""
        words = text.split()
        seconds = max(MIN_UTTERANCE_S, len(words) * SECONDS_PER_WORD)
        loop = asyncio.get_running_loop()
        started = loop.time()
        self._frame = 0
        self._quiet_since = None
        utterance = self._utterance = Utterance()
        self.speaking = True
        try:
            for tick in range(1, math.ceil(seconds / self.latency.stt_interim_s)):
                await asyncio.sleep(started + tick * self.latency.stt_interim_s - loop.time())
                heard = (tick - 1) * self.latency.stt_interim_s + FRAME_S
                partial = words[: int(heard / seconds * len(words))]
                if partial:
                    self._transcribe(" ".join(partial).rstrip(".?!।,"), language, utterance, final=False)
            await asyncio.sleep(max(0.0, started + seconds - loop.time()))
        finally:
            self.speaking = False
            self._quiet_since = loop.time()
        await asyncio.sleep(self.latency.stt_final_s)
        self._transcribe(text, language, utterance, final=True)

    def _transcribe(
        self, text: str, language: str | None, utterance: Utterance, *, final: bool
    ) -> None:
        if self.stt is None or self.stt.closed:
            if final:
                self._waiting.append((text, language, utterance))
            return
        heard = " ".join(utterance.received(text.split()))
        if heard:
            self.stt.emit(
                Transcript(
                    text=heard, is_final=final, endpoint=final, confidence=0.95,
                    language=language, provider=self.stt.provider,
                )
            )

    # -- room events (the subset of livekit.rtc.Room a handler needs) --------

    def on(self, event: str, handler: Callable[..., Any]) -> None:
        """Subscribe like ``room.on(...)``: ``sip_dtmf_received``, ``participant_disconnected``."""
        self._handlers.setdefault(event, []).append(handler)

    def emit(self, event: str, payload: Any = None) -> None:
        for handler in self._handlers.get(event, []):
            result = handler(payload)
            if asyncio.iscoroutine(result):
                task = asyncio.ensure_future(result)
                self._background.add(task)
                task.add_done_callback(self._background.discard)

    async def press(self, digits: str, *, gap_s: float = 0.15) -> None:
        """Inject DTMF. Digits never become audio, transcript or LLM input."""
        for digit in digits.upper():
            if digit not in _DTMF_CODES:
                raise ValueError(f"not a DTMF digit: {digit!r}")
            self.dtmf += digit
            self.emit("sip_dtmf_received", SipDTMF(_DTMF_CODES[digit], digit))
            await asyncio.sleep(gap_s)

    def hang_up(self) -> None:
        if not self.hung_up.is_set():
            self.speaking = False
            self.hung_up.set()
            self.emit("participant_disconnected")

    # -- CallControl: recorded, never dialled --------------------------------

    async def transfer(self, destination: str) -> bool:
        self.transfers.append(destination)
        return True

    async def hangup(self) -> None:
        self.hang_up()


_lines: dict[str, SimLine] = {}


@contextmanager
def registered(line: SimLine) -> Iterator[SimLine]:
    """Make ``line`` visible to the provider fakes built for its call."""
    if line.key in _lines:
        raise RuntimeError(f"a simulated call with id {line.key!r} is already running")
    _lines[line.key] = line
    try:
        yield line
    finally:
        del _lines[line.key]


def get_line(key: str) -> SimLine:
    try:
        return _lines[key]
    except KeyError:
        raise RuntimeError("simulated providers only work inside a SimCall") from None
