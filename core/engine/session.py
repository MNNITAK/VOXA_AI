"""The voice session orchestrator.

This is the engine. It owns the loop that turns caller audio into agent audio:

    audio in ─▶ VAD ─▶ STT ─▶ turn detection ─▶ LLM ─▶ sentences ─▶ TTS ─▶ audio out
                 │                                                            │
                 └──────────────── barge-in ──────────────────────────────────┘

Everything above the media transport lives here, and the transport only has to
push PCM in and pull PCM out.

Concurrency is where voice engines actually break, so three rules are enforced
throughout:

1. **One response in flight.** Every generation carries a monotonically
   increasing id. A task that finishes after its generation has been superseded
   discards its output rather than writing it to the caller - this is what stops
   a cancelled turn from bleeding audio into the next one.
2. **The audio path never blocks.** ``push_audio`` does VAD and a non-blocking
   socket write, nothing more. Provider I/O happens on separate tasks.
3. **Cancellation is always safe.** Barge-in can arrive at any point - between
   LLM tokens, mid-TTS, during a tool call - and each of those points either
   completes or unwinds without corrupting conversation state.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
import uuid
from enum import Enum
from typing import Any

from core.config import languages
from core.config.enums import CallStatus, Modality
from core.config.prompt import build_first_message, build_system_prompt
from core.config.schemas import AgentConfig
from core.engine.answers import STT_LAG_S, Question, Reply, Verdict, closing_question, judge
from core.engine.apology import cannot_hear
from core.engine.audio import PlaybackBuffer, convert
from core.engine.context import ConversationContext
from core.engine.events import EventBus, EventType
from core.engine.guards import SpeechGuard
from core.engine.text import SentenceChunker, strip_markup, truncate_at_played
from core.engine.tools import CallControl, ToolExecutionContext, ToolRegistry
from core.engine.tools.bridge import QuestionGate
from core.engine.turn import BargeInGate, TurnDecision, TurnDetector
from core.engine import silero
from core.engine.vad import EnergyVAD, VADProtocol
from core.telemetry.vad_trace import VADTraceRecorder
from core.providers import registry
from core.providers.base import (
    ENGINE_FORMAT,
    AudioFormat,
    LLMDelta,
    Pricing,
    ProviderError,
    STTStream,
    ToolCall,
    Transcript,
    Usage,
    VoiceSettings,
)
from core.providers.chain import AllProvidersFailed
from core.telemetry.metrics import CallMetrics

logger = logging.getLogger(__name__)

#: Audio frame the engine works in. 20 ms at 16 kHz mono.
FRAME_MS = 20.0

#: One queued sentence: its transcript segment, its audio channel, and the
#: task filling that channel.
SpeechItem = tuple[dict[str, Any], "asyncio.Queue[tuple[bytes, str] | None]", "asyncio.Task[None]"]

#: Ceiling on consecutive tool round-trips before we force a spoken answer.
#: Without it a confused model can loop tool calls while the caller waits.
MAX_TOOL_ITERATIONS = 5
#: Times one reply may go back to an open question before the model is heard again.
MAX_SETTLED = 2

#: How long after the agent's audio stops that its echo can still arrive.
#:
#: Echo lags the audio that caused it - the round trip through the carrier and
#: the far-end handset is not instant, and STT adds its own delay on top. A
#: window that closed the moment playback drained would let the tail of the
#: agent's own last sentence through as caller speech, which is precisely the
#: text most likely to commit a turn, because it arrives during the silence the
#: endpointer is waiting for.
ECHO_TAIL_MS = 800.0

#: How long to wait for the media path before greeting anyway. Long enough for
#: a carrier to finish setting up RTP, short enough that a caller on a silent
#: line is not left wondering whether anyone picked up.
MEDIA_READY_TIMEOUT_S = 2.5

#: Audio the media transport may still hold after our playback buffer drains
#: (``worker.transport.TARGET_QUEUE_MS``, rounded up). A line counts as delivered
#: only once this has passed with the caller still connected.
TRANSPORT_QUEUE_S = 0.35

#: Caller audio kept while no STT stream is open (connecting, or reconnecting
#: after a drop) and sent once one is, so the first words are not lost.
STT_BACKLOG_S = 10.0
#: The backlog goes out in pieces of this size (250 ms).
STT_BACKLOG_CHUNK = 8_000
#: A stream that ends sooner than this after opening was not merely idle: the
#: next provider in the chain is tried, and reconnecting backs off.
STT_MIN_LIFE_S = 5.0
STT_MAX_RETRY_S = 2.0
STT_FIRST_RETRY_S = 0.5
#: The first attempt to connect, over the whole chain: long enough for the first
#: provider to time out (5 s) and the next to answer.
STT_FIRST_ATTEMPT_S = 8.0
#: Any later one, shared among the providers so that each gets a turn. It ends early
#: when giving up is due, to make way for the attempt that decides.
STT_ATTEMPT_S = 5.0
#: A stream that takes no audio for this long is dead.
STT_SEND_S = 3.0
#: Giving up is due after this much caller audio with no stream to take it, or this
#: much of their voice into streams that then broke, without one word transcribed.
#: Audio, not time: a line on hold loses nothing, and neither does a silent caller.
#: The agent then apologises and hangs up, but only once it has finished speaking
#: and one more attempt has failed.
STT_GIVE_UP_S = 8.0
STT_FLAPPING_VOICE_S = 10.0
#: A stream that stays open this long works, even if nothing was transcribed.
STT_PROVEN_S = 10.0
#: One that stays open this long has transcribed the audio kept for it, if any could be.
STT_DELIVERED_S = 2.0

#: PIN capture ends by itself this long after it began or after the last key.
#: Only a backstop against a caller left unheard: the keypad collector gives up
#: sooner (ARCHITECTURE §7.3).
PIN_CAPTURE_LIMIT_S = 45.0

#: How long after the agent finishes a question a "haan" said during it is taken
#: as the answer, unless the caller says more.
HELD_ANSWER_MS = 700.0
#: How often in a row the agent repeats its question because it cannot tell
#: whether the caller's "haan" was the answer. Then the silence prompts take over.
MAX_REPEATS = 2


class SessionState(str, Enum):
    IDLE = "idle"
    LISTENING = "listening"
    THINKING = "thinking"
    SPEAKING = "speaking"
    ENDING = "ending"
    ENDED = "ended"


class VoiceSession:
    """Orchestrates one call."""

    def __init__(
        self,
        call_id: str,
        config: AgentConfig,
        credentials: registry.CredentialResolver,
        *,
        call_control: CallControl | None = None,
        phone_number: str | None = None,
        output_format: AudioFormat | None = None,
        metadata: dict[str, Any] | None = None,
        direction: str | None = None,
        extra_context: str | None = None,
        first_message_interruptible: bool = True,
        await_answer: bool = False,
    ) -> None:
        """``await_answer`` is for dialled calls, whose session exists while the
        phone rings: nothing is spoken, heard or timed until
        :meth:`mark_answered`. Without it the first caller audio is the answer.

        ``first_message_interruptible=False`` is for a mandatory disclosure; see
        :meth:`say`.
        """
        self.call_id = call_id
        #: ``outbound``/``inbound``/``web`` when known; shapes the prompt.
        self.direction = direction
        self._extra_context = extra_context
        self.config = config
        self.phone_number = phone_number
        self.metadata = metadata or {}

        self.state = SessionState.IDLE
        self.status = CallStatus.IN_PROGRESS
        #: Set once caller audio arrives, proving the media path is up. The
        #: greeting waits on this - see :meth:`_greet_when_audible`.
        self._media_ready = False
        self._await_answer = await_answer
        self.first_message_interruptible = first_message_interruptible
        #: Epoch seconds at which the call was answered; ``None`` while ringing.
        self.answered_at: float | None = None
        self._answered = asyncio.Event()
        #: The caller disconnected, so nothing played from here on is heard.
        self._caller_gone = False
        self.events = EventBus(session_id=call_id)
        self.metrics = CallMetrics(call_id)

        # -- audio ---------------------------------------------------------
        self.input_format = ENGINE_FORMAT
        self.output_format = output_format or AudioFormat(
            sample_rate=config.voice.sample_rate, encoding="pcm_s16le"
        )
        self.playback = PlaybackBuffer(self.output_format)

        # -- detection -----------------------------------------------------
        # Silero where it loads, energy where it does not. The neural detector
        # answers "does this sound like a human talking?" instead of "is this
        # louder than the room?", which is the question that actually matters
        # on a line with a fan, a television or a quiet caller. `load()` returns
        # None rather than raising, because a missing wheel must not stop a call
        # connecting - it degrades to a worse detector, not to no service.
        self.vad: VADProtocol = silero.load(
            sensitivity=config.barge_in.sensitivity,
            sample_rate=self.input_format.sample_rate,
            frame_ms=FRAME_MS,
        ) or EnergyVAD.from_sensitivity(
            config.barge_in.sensitivity,
            sample_rate=self.input_format.sample_rate,
            frame_ms=FRAME_MS,
        )
        self.barge_in = BargeInGate(config.barge_in)
        self.turn_detector = TurnDetector(
            config.turn_detection, is_backchannel=self.barge_in.is_backchannel
        )

        # Per-frame VAD diagnostics. A buffer, not a client: it never awaits,
        # never opens a socket and never touches the database, so the audio
        # callback cannot be slowed or stalled by anything downstream of it.
        # Draining and shipping belong to the worker's reporter.
        self.vad_trace = VADTraceRecorder(
            call_id=self.call_id,
            session_id=self.call_id,
            agent_id=str(self.metadata.get("agent_id", "")),
            config=self.vad.config_snapshot(),
            frame_ms=FRAME_MS,
        )

        # -- conversation --------------------------------------------------
        self.context = ConversationContext(
            build_system_prompt(config, direction=direction, extra_context=extra_context)
        )
        self.context.active_language = config.language.output_language

        self.tools = ToolRegistry(
            config.tools,
            ToolExecutionContext(
                call_id=call_id,
                phone_number=phone_number,
                agent_name=config.name,
                variables=config.variables,
                call_control=call_control,
                transfer_number=config.transfer_number,
                metadata=self.metadata,
            ),
        )

        # -- provider chains -----------------------------------------------
        observer = self._on_chain_event
        self.credentials = credentials
        self.stt_chain = registry.build_stt_chain(config.stt, credentials, observer=observer)
        self.tts_chain = registry.build_tts_chain(config.tts, credentials, observer=observer)
        self.llm_chain = registry.build_llm_chain(config.llm, credentials, observer=observer)

        # -- runtime state -------------------------------------------------
        self._stt_stream: STTStream | None = None
        self._stt_reader: asyncio.Task[None] | None = None
        #: The first connection, or a reconnection, in progress.
        self._stt_task: asyncio.Task[None] | None = None
        self._stt_backlog = bytearray()
        #: False until the first connection has been attempted; from then on
        #: caller audio with no stream to go to causes a reconnection.
        self._stt_started = False
        self._stt_opened_at = 0.0
        #: When the last backlog had been sent, and how far back its audio went.
        self._stt_caught_up_at = 0.0
        self._stt_backlog_from = 0.0
        self._stt_retry_at = 0.0
        #: Connections in a row that failed or did not last.
        self._stt_failures = 0
        #: A stream broke, and no word has been transcribed since.
        self._stt_in_doubt = False
        #: Since then, in seconds: caller audio without a stream, and voice into one.
        self._stt_deaf_s = 0.0
        self._stt_lost_voice_s = 0.0
        #: The attempt that decides whether to hang up has been started.
        self._stt_last_try = False
        #: Dead streams being closed, off the audio path.
        self._stt_closing: set[asyncio.Task[None]] = set()
        self._response_task: asyncio.Task[None] | None = None
        self._monitor_task: asyncio.Task[None] | None = None
        self._opening_task: asyncio.Task[None] | None = None
        self._floor_task: asyncio.Task[None] | None = None
        #: The agent is speaking a line that must be heard in full: barge-in is
        #: not evaluated and no caller turn is committed. What the caller says
        #: meanwhile is transcribed as usual and answered afterwards.
        self._floor_held = False
        #: Part of the current utterance could not be synthesised.
        self._synthesis_failed = False
        #: Reads every sentence of the model before it is spoken (``guards.install``).
        self.speech_guard: SpeechGuard | None = None
        #: Who asks fixed questions of the platform (``tools.bridge.ConnectorBridge``), if anybody.
        self.question_gate: QuestionGate | None = None
        self._pin_capture = False
        #: When capture began or a key was last pressed.
        self._pin_active_at = 0.0
        #: The call was handed to somebody else, who is still on the line.
        self.transferred = False
        #: Every stretch of voice since the last turn: ``[start, end]``.
        self._voice: list[list[float]] = []
        #: A backchannel set aside while the agent was asking something.
        self._held_answer: Reply | None = None
        #: The question being repeated, as it was first asked.
        self._repeated: Question | None = None
        self._repeat_next: Question | None = None
        self._repeats = 0
        self._repeat_task: asyncio.Task[None] | None = None
        #: The line being spoken is a read-back that asks to confirm an action.
        self._reading_back = False
        #: Since when the caller is owed a reaction: they said something that was
        #: not taken as a turn.
        self._owed_since: float | None = None
        #: What one input frame costs on the STT provider currently serving.
        self._stt_pricing = Pricing()
        #: Incremented on every new response; stale tasks compare against it.
        self._generation = 0
        #: Segments of the utterance currently playing, each paired with the
        #: audio duration it produced. Needed to reconstruct what the caller
        #: actually heard when a barge-in lands mid-sentence.
        self._segments: list[dict[str, Any]] = []
        #: Total audio duration pushed to playback for the current utterance.
        self._pushed_audio_ms = 0.0
        #: Whether the utterance described by ``_segments`` has already been
        #: written to history. Distinguishes "this reply was cancelled before
        #: anything recorded it" from "this reply finished and was recorded" -
        #: which look identical from ``_segments`` alone, because segments
        #: outlive the turn that produced them.
        self._utterance_recorded = False
        #: In-flight synthesis tasks for the current utterance. The queue they
        #: feed is owned by its writer, not stored here - see _begin_pipeline.
        self._synth_tasks: list[asyncio.Task[Any]] = []
        #: Caps concurrent TTS requests so a long reply cannot open a dozen
        #: sockets at once; three is enough to stay ahead of playback.
        self._synth_limit = asyncio.Semaphore(3)
        self._silence_prompts_sent = 0
        self._pending_hangup = False
        self._closed = False
        self._input_frame_bytes = int(
            self.input_format.bytes_per_second * FRAME_MS / 1000
        )
        self._input_residue = bytearray()
        #: When the agent was last audible to the caller, and what it was
        #: saying. Together these are what an incoming transcript is tested
        #: against to decide whether it is the caller or the agent's own echo.
        self._agent_audible_at: float | None = None
        self._recent_agent_text = ""
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------ #
    #  Lifecycle
    # ------------------------------------------------------------------ #

    async def start(self) -> None:
        """Open the STT stream and greet the caller."""
        if self.state is not SessionState.IDLE:
            return

        self.events.emit(
            EventType.SESSION_STARTED,
            agent=self.config.name,
            phone_number=self.phone_number,
            language=self.config.language.output_language,
        )

        # Refuse to run an agent whose providers have no credentials.
        #
        # Without this the call connects, every provider raises
        # ProviderNotConfigured, the chain exhausts, and even the fallback
        # apology cannot be spoken - the caller gets a live line with total
        # silence and the operator gets no explanation. Failing here turns that
        # into one clear error on the call record and the Logs page.
        if missing := self._unconfigured_modalities():
            detail = "; ".join(
                f"{modality.upper()} has no credential for: {', '.join(providers)}"
                for modality, providers in missing.items()
            )
            logger.error("call %s: agent cannot run - %s", self.call_id, detail)
            self.events.emit(
                EventType.SESSION_ERROR,
                error=f"Agent '{self.config.name}' is not runnable. {detail}",
                fatal=True,
                missing_credentials=missing,
            )
            self.status = CallStatus.FAILED
            await self.aclose()
            return

        # The greeting does not depend on STT, so start synthesising it *now*,
        # in parallel with opening the transcription socket.
        #
        # Doing these in series is what made callers hang up: they answered to
        # the sum of both setup costs - STT connect, then a cold TLS handshake
        # to the TTS provider, then synthesis - roughly two seconds of dead air
        # before the first word. Overlapping them cuts that substantially, and
        # the caller cannot say anything worth transcribing during the greeting
        # anyway.
        greeting = build_first_message(self.config)
        greet_task: asyncio.Task[None] | None = None
        # A non-interruptible first message is a mandatory disclosure, so it is
        # spoken even by an agent that otherwise lets the caller talk first.
        if greeting and not (self.config.wait_for_greeting and self.first_message_interruptible):
            greet_task = asyncio.create_task(
                self._greet_when_audible(greeting), name=f"greeting-{self.call_id}"
            )

        if self._await_answer:
            # The STT socket waits for the answer: providers close one that gets
            # no audio (Deepgram after 10 s), and a phone may ring for longer.
            # Not awaited, because the phone may ring out, and the caller of
            # start() has to be free to notice that.
            self._start_monitor()
            self._opening_task = asyncio.create_task(
                self._open_when_answered(greet_task), name=f"opening-{self.call_id}"
            )
            return

        if await self._open_first_stt(greet_task):
            self._start_monitor()
            await self._open_conversation(greet_task)

    def _start_monitor(self) -> None:
        self._monitor_task = asyncio.create_task(self._monitor_loop(), name=f"monitor-{self.call_id}")
        self.events.emit(EventType.SESSION_READY)

    async def _open_when_answered(self, greet_task: asyncio.Task[None] | None) -> None:
        await self._answered.wait()
        # In parallel with the greeting; caller audio is kept until it is open.
        self._stt_task = asyncio.create_task(
            self._open_first_stt(greet_task), name=f"stt-open-{self.call_id}"
        )
        await self._open_conversation(greet_task)

    async def _open_first_stt(self, greet_task: asyncio.Task[None] | None) -> bool:
        """Open transcription. Without it there is no conversation: end the call."""
        try:
            try:
                await self._open_stt(STT_FIRST_ATTEMPT_S)
            except AllProvidersFailed as exc:
                # Often there is no other provider, and one refused connection
                # should not cost the call.
                logger.warning("call %s: STT did not open, trying again: %s", self.call_id, exc)
                await asyncio.sleep(STT_FIRST_RETRY_S)
                await self._open_stt(STT_ATTEMPT_S, last_resort=True)
        except AllProvidersFailed as exc:
            if greet_task:
                greet_task.cancel()
                await asyncio.gather(greet_task, return_exceptions=True)
            await self._wait_for_media()
            await self._end_unheard(str(exc))
            return False
        finally:
            self._stt_started = True
        return True

    async def _open_conversation(self, greet_task: asyncio.Task[None] | None) -> None:
        """See the greeting through, or let the model improvise one."""
        if greet_task:
            try:
                await greet_task
            except asyncio.CancelledError:
                # A barge-in during the greeting cancels this task, and that is
                # entirely normal - the caller interrupted. Letting it propagate
                # tore the whole call down: CancelledError is a BaseException,
                # so the worker's `except Exception` never saw it, the call was
                # recorded as `completed` after ~3 s with no error, and the
                # caller was left on a dead line. Any interrupted greeting hit
                # this; on a PSTN leg the agent's own echo triggered it every
                # single call.
                #
                # Only swallow it when the *greeting* was cancelled. If this
                # coroutine was itself cancelled, that is a real shutdown and
                # must propagate.
                if not greet_task.cancelled():
                    raise
                logger.info("call %s: greeting interrupted by the caller", self.call_id)
            if self.state is not SessionState.ENDED:
                self.state = SessionState.LISTENING
        elif not self.config.wait_for_greeting:
            # No scripted greeting: let the model improvise from the prompt.
            if self._await_answer:
                await self._answered.wait()
            else:
                self.mark_answered()
            self.state = SessionState.LISTENING
            await self._respond(user_text=None, reason="greeting")
        else:
            self.state = SessionState.LISTENING

    def mark_answered(self) -> None:
        """The call was answered: the conversation and its clocks start now.

        The worker calls this when the SIP leg becomes active. Idempotent.
        """
        if self._closed or self.answered_at is not None:
            return
        self.answered_at = time.time()
        self.turn_detector.mark_agent_active()
        self._answered.set()
        self.events.emit(EventType.CALL_ANSWERED)

    async def wait_answered(self) -> None:
        await self._answered.wait()

    def mark_caller_gone(self) -> None:
        """The caller hung up; audio still playing out is no longer heard."""
        self._caller_gone = True

    def add_system_note(self, text: str) -> None:
        """Give the model trusted context from its next reply on.

        Used after PIN verification. The text reaches neither the transcript nor
        the event stream, and stays above the non-negotiable rules.
        """
        self.context.add_system_note(text)

    async def take_last_words(self, within_s: float) -> bool:
        """The caller has gone. What they said last still counts, but gets no reply.
        False if they had gone on speaking and nobody knows the words: "yeah, but-".

        The speech recogniser only gives its final words after a silence, which no
        longer comes from the line.
        """
        deadline = time.monotonic() + within_s
        silence = bytes(int(self.input_format.bytes_per_second / 10) & ~1)  # 100 ms
        detector = self.turn_detector
        while time.monotonic() < deadline and not self._closed:
            if detector.has_pending_text and not detector.has_interim and self._words_fit_voice():
                break
            if not (self._voice or detector.has_interim) or self._stt_stream is None:
                break
            with contextlib.suppress(Exception):
                await self._send_to_stt(self._stt_stream, silence)
            await asyncio.sleep(0.05)
        held, self._held_answer = self._held_answer, None
        text = detector.current_text.strip() or (held.text if held else "")
        complete = self._words_fit_voice(text)
        if not text or self._closed or self._pin_capture:
            return complete
        self.events.emit(EventType.TURN_COMPLETED, text=text, reason="caller_left", endpoint_ms=0.0)
        self.context.add_user(
            text, language=self.context.active_language, provider=self.stt_chain.active_provider
        )
        detector.reset()
        return complete

    def _words_fit_voice(self, text: str | None = None) -> bool:
        """Whether the words of this turn can be all of what was said in it: none of
        the stretches of voice is without a word, and none went on after the last one came."""
        text = self.turn_detector.current_text if text is None else text
        if not self._voice:
            return True
        came_at = self.turn_detector.last_word_at
        began, last = self._voice[-1]
        # Of one stretch, the end counts on a little after the voice does.
        late = last > came_at + 0.3 or len(self._voice) > 1 and began > came_at
        return len(self._voice) <= len(text.split()) and not late

    @property
    def pin_capture(self) -> bool:
        return self._pin_capture

    def take_over(self, config: AgentConfig, *, extra_context: str | None = None) -> None:
        """Another agent goes on with this call, once the caller has been verified.

        It brings its instructions, tools, time limit and ``extra_context``; None keeps what there is. What the call sounds like
        and how it listens was set up at the start and stays, so ``config`` must have
        the same providers and voice. What was said so far stays too.
        """
        self.config = config
        if extra_context is not None:
            self._extra_context = extra_context
        self.context.system_prompt = build_system_prompt(
            config, direction=self.direction, extra_context=self._extra_context
        )
        self.tools.set_tools(config.tools)
        context = self.tools.context
        context.agent_name, context.variables = config.name, config.variables
        context.transfer_number = config.transfer_number

    def set_pin_capture(self, enabled: bool) -> None:
        """Keep a spoken PIN out of everything while digits are keyed in.

        Caller audio is replaced by silence before it reaches the STT provider
        (silence, so the socket stays open), and any transcript that still
        arrives is dropped before the transcript, the LLM and the monitor. An
        unfinished caller turn is discarded: it may already hold digits.

        Silence prompts are off meanwhile. Whoever turned capture on has its own,
        shorter time limit; the engine ends it after ``PIN_CAPTURE_LIMIT_S``
        without a key press, so that the caller is never left unheard.
        """
        if enabled == self._pin_capture:
            return
        self._pin_capture = enabled
        self._pin_active_at = time.monotonic()
        self._stt_backlog.clear()
        self._held_answer = None
        self.turn_detector.reset()

    def note_keypress(self) -> None:
        """The caller pressed a key, which is as good as speaking for the idle clock.

        Takes no digit: the engine must not know which.
        """
        self._pin_active_at = time.monotonic()
        self._silence_prompts_sent = 0
        self.turn_detector.mark_agent_active()

    async def _greet_when_audible(self, greeting: str) -> None:
        """Speak the greeting, but not before the caller can hear it.

        On a SIP leg the RTP path is not necessarily up the moment the agent
        joins the room: the carrier is still completing the INVITE. Audio sent
        into that window is simply discarded, and on live inbound calls the
        entire greeting vanished - the caller answered to silence and the first
        thing they heard was the "Are you still there?" prompt several seconds
        later.

        Inbound audio arriving is proof the media path is established in at
        least one direction, which in practice means both. The timeout is a
        backstop: a caller on a perfectly silent line still gets greeted.
        """
        if self._await_answer:
            await self._answered.wait()
        await self._wait_for_media()
        if not self._await_answer:
            self.mark_answered()
        if self.first_message_interruptible:
            await self.say(greeting)
        else:
            await self.say(
                greeting, interruptible=False, delivered_event=EventType.DISCLOSURE_COMPLETED
            )

    async def _wait_for_media(self) -> None:
        deadline = time.monotonic() + MEDIA_READY_TIMEOUT_S
        while not self._media_ready and not self._closed and time.monotonic() < deadline:
            await asyncio.sleep(0.02)
        if not self._media_ready:
            logger.warning(
                "call %s: no inbound audio after %.1fs - speaking anyway",
                self.call_id,
                MEDIA_READY_TIMEOUT_S,
            )

    def _unconfigured_modalities(self) -> dict[str, list[str]]:
        """Modalities where *no* link in the chain has a usable credential.

        A chain with one dead link is fine - that is what failover is for. A
        chain where every link is missing a credential cannot ever serve, and
        the call is doomed before it is dialled.
        """
        missing: dict[str, list[str]] = {}
        for modality, chain in (
            (Modality.STT, self.config.stt),
            (Modality.TTS, self.config.tts),
            (Modality.LLM, self.config.llm),
        ):
            providers = [link.provider for link in chain.enabled_links()]
            if not any(
                self.credentials.get(provider, str(modality)) for provider in providers
            ):
                missing[str(modality)] = providers
        return missing

    async def aclose(self) -> None:
        """Tear down. Idempotent and safe to call from any state."""
        if self._closed:
            return
        self._closed = True
        self.state = SessionState.ENDED

        await self._cancel_response()

        background = (
            self._monitor_task, self._stt_reader, self._stt_task, self._opening_task, self._floor_task,
            self._repeat_task,
            *self._stt_closing,
        )
        # Not the current task: the monitor loop closes the session itself on
        # silence or maximum duration, and cancelling it here would stop this
        # teardown halfway, leaving the STT socket open.
        pending = [t for t in background if t and t is not asyncio.current_task()]
        for task in pending:
            if not task.done():
                task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        # A line cut off above says "listening" as it unwinds, and whoever waits
        # for the end of the call waits for this state.
        self.state = SessionState.ENDED

        if self._stt_stream:
            with contextlib.suppress(Exception):
                await self._stt_stream.stop_stream()
            self._stt_stream = None

        self.playback.close()
        self.metrics.finalise()

        self.events.emit(
            EventType.SESSION_ENDED,
            status=str(self.status),
            duration_s=round(self.metrics.duration_s, 2),
            turns=len(self.metrics.turns),
            cost=self.metrics.cost.to_dict(),
        )

        await asyncio.gather(
            self.stt_chain.aclose(),
            self.tts_chain.aclose(),
            self.llm_chain.aclose(),
            self.tools.aclose(),
            return_exceptions=True,
        )
        await self.events.aclose()

    # ------------------------------------------------------------------ #
    #  Audio input
    # ------------------------------------------------------------------ #

    async def push_audio(self, data: bytes, *, sample_rate: int | None = None) -> None:
        """Feed caller audio. Called from the transport's receive loop.

        Must stay cheap: this runs 50 times a second per call.
        """
        if self._closed or not data:
            return

        if self.answered_at is None:
            if self._await_answer:
                # Early media: ringback tone or a carrier announcement.
                return
            self.mark_answered()
        self._media_ready = True

        if sample_rate and sample_rate != self.input_format.sample_rate:
            data = convert(
                data, AudioFormat(sample_rate=sample_rate), self.input_format
            )

        # Reslice into exact VAD frames - providers and transports deliver
        # arbitrary sizes, and VAD timing assumes a fixed frame duration.
        self._input_residue.extend(data)
        while len(self._input_residue) >= self._input_frame_bytes:
            frame = bytes(self._input_residue[: self._input_frame_bytes])
            del self._input_residue[: self._input_frame_bytes]
            await self._process_frame(frame)

    async def _process_frame(self, frame: bytes) -> None:
        vad_result = self.vad.process(frame)
        self._count_unheard(vad_result.is_speech)

        # Observe the decision that was just made, before anything acts on it.
        # `agent_audible` is the same condition barge-in uses for "the caller
        # can actually hear us", and recording it per frame is what makes echo
        # and false barge-in diagnosable later: reconstructing it afterwards
        # from coarse speech events loses exactly the edges that matter.
        agent_audible = self._agent_audible
        if agent_audible:
            # Stamped every frame, so `_is_agent_echo` can tell how long ago
            # the caller last had the agent's voice in their ear.
            self._agent_audible_at = time.perf_counter()

        self.vad_trace.record_live(vad_result, agent_audible=agent_audible)

        if vad_result.speech_started:
            self.events.emit(EventType.USER_SPEECH_STARTED, energy=round(vad_result.energy, 4))
            self._silence_prompts_sent = 0
            now = time.monotonic()
            self._voice.append([now - vad_result.speech_duration_ms / 1000, now])
            # A noisy line starts one every second; only the recent ones matter.
            del self._voice[:-20]
        elif vad_result.is_speech and self._voice:
            self._voice[-1][1] = time.monotonic()
        elif vad_result.speech_ended:
            self.events.emit(EventType.USER_SPEECH_ENDED)

        # Barge-in is evaluated before anything else: the whole point is to
        # react before the caller has to repeat themselves.
        #
        # `played_ms > 0` is load-bearing, not a micro-optimisation. The state
        # flips to SPEAKING the moment synthesis *starts*, which can be a second
        # or more before any audio actually reaches the caller. Interrupting in
        # that window cancels a reply the caller never heard - and since they
        # are hearing silence they speak again, cancelling the next reply too.
        # A live call deadlocked exactly this way: the caller said "hello?"
        # three times and every response was killed at played_ms=0.
        # There is nothing to interrupt until the caller has heard something.
        if agent_audible and not self._floor_held:
            decision = self.barge_in.evaluate(
                vad_result,
                self.turn_detector.current_text,
                interim=self.turn_detector.has_interim,
                played_ms=self.playback.played_ms,
                agent_text=self._attempted_text,
            )
            if decision.should_interrupt:
                await self._handle_barge_in(decision.reason)

        self.turn_detector.on_vad(vad_result)

        heard = bytes(len(frame)) if self._pin_capture else frame
        if (stream := self._stt_stream) is None:
            self._hold_for_stt(heard)
        else:
            try:
                await self._send_to_stt(stream, heard)
            except ProviderError as exc:
                self._on_stt_lost(stream, str(exc), took_audio=False)
                self._hold_for_stt(heard)

        if self._floor_held:
            return
        decision = self.turn_detector.evaluate()
        if decision.should_commit:
            if decision.stt_lag_ms is not None:
                # To check STT_LAG_S against real calls. No words here.
                logger.info(
                    "call %s: stt lag %.0f ms (%s, %s)",
                    self.call_id, decision.stt_lag_ms, self.stt_chain.active_provider, decision.reason,
                )
            if decision.reason == "lone_backchannel":
                # Noise kept the turn open. No words here.
                self.metrics.lone_backchannels += 1
                logger.info("call %s: lone_backchannel commit", self.call_id)
            backchannel = self.barge_in.is_backchannel(decision.text)
            if backchannel and self._agent_audible:
                # "Haan" while the agent talks means "go on", so it is not a
                # turn: committing it would cut the agent off. Once the agent
                # has finished, the same word is an answer.
                self.turn_detector.reset()
                self._held_answer = self._as_reply(decision)
                return
            if backchannel:
                await self._on_backchannel(self._as_reply(decision), decision)
                return
            await self._on_turn_committed(
                decision.text, decision.reason, decision.language, decision.endpoint_ms
            )
        elif self._held_answer is not None:
            await self._settle_held_answer()

    def _as_reply(self, decision: TurnDecision) -> Reply:
        # What was heard so far belongs to these words, not to the next ones. A
        # voice that goes on counts for neither: it began before either.
        voice, self._voice = tuple((start, end) for start, end in self._voice), []
        return Reply(
            decision.text, decision.language, decision.first_word_at, decision.last_word_at, voice,
            caught_up_at=self._stt_caught_up_at, backlog_from=self._stt_backlog_from,
        )

    async def _settle_held_answer(self) -> None:
        """Decide about a "haan" said during a question, once nothing else has followed it."""
        if self.state is not SessionState.LISTENING or self.playback.is_draining:
            return
        held = self._held_answer
        if held is None or self.turn_detector.has_pending_text:
            self._held_answer = None
            return
        wait_until = self.playback.drained_at + HELD_ANSWER_MS / 1000
        if self._voice:
            # The caller may be going on. If no words come of it, it was noise.
            wait_until = max(wait_until, self._voice[0][0] + STT_LAG_S)
        if time.monotonic() < wait_until:
            return
        self._held_answer = None
        await self._on_backchannel(held)

    async def _on_backchannel(self, reply: Reply, decision: TurnDecision | None = None) -> None:
        """A "haan" and nothing else, and the agent has finished speaking.

        ``decision`` is None if it was said while the agent still spoke.
        """
        question = self._question()
        if question is None:
            # About a statement: "go on" if said over it, otherwise a turn.
            verdict = Verdict.ACCEPT if decision else Verdict.TOO_EARLY
        else:
            verdict = judge(question, reply, lag_s=STT_LAG_S)
            logger.info("call %s: %r to a question: %s", self.call_id, reply.text, verdict.value)

        if verdict is Verdict.UNSURE and self._reading_back and (
            reply.first_word_at >= reply.caught_up_at + STT_LAG_S
        ):
            # The tool bridge judges replies to a read-back itself, by a stricter
            # rule, and reads it out again when in doubt.
            verdict = Verdict.ACCEPT

        if verdict is Verdict.ACCEPT:
            reason, endpoint_ms = (
                (decision.reason, decision.endpoint_ms) if decision else ("held_backchannel", 0.0)
            )
            await self._on_turn_committed(reply.text, reason, reply.language, endpoint_ms)
            return

        self.turn_detector.reset()
        if self.state is not SessionState.LISTENING:
            return  # a reply to what they said before is on its way
        if verdict is Verdict.UNSURE and not self._reading_back and self._repeats < MAX_REPEATS:
            self._repeats += 1
            self._repeat_next = question
            self._repeat_task = asyncio.create_task(
                self._say_unless_superseded(question.text), name=f"repeat-{self.call_id}"
            )
        else:
            self._owed_since = time.monotonic()

    def _question(self) -> Question | None:
        """What the agent's last line asked, and when the caller heard it."""
        # They heard all of a repeated question the first time.
        if self._repeated is not None and self._segments:
            return self._repeated
        return closing_question(self._segments, self.playback.drained_at + TRANSPORT_QUEUE_S)

    # ------------------------------------------------------------------ #
    #  Audio output
    # ------------------------------------------------------------------ #

    async def read_audio(self, size: int, *, timeout: float | None = 0.1) -> bytes:
        """Pull synthesised audio for the transport."""
        return await self.playback.read(size, timeout=timeout)

    def read_audio_nowait(self, size: int) -> bytes:
        return self.playback.read_nowait(size)

    # ------------------------------------------------------------------ #
    #  STT
    # ------------------------------------------------------------------ #

    async def _open_stt(self, within_s: float, *, last_resort: bool = False) -> None:
        attempt_by = time.monotonic() + within_s
        lang = self.config.language
        result = await self.stt_chain.execute(
            lambda provider, link: provider.start_stream(
                # After a reconnection, the language they turned out to speak.
                language=(self.context.active_language if lang.auto_detect else None)
                or lang.input_language,
                sample_rate=self.input_format.sample_rate,
                detect_language=lang.auto_detect,
                candidates=lang.detect_candidates,
            ),
            budget_ms=within_s * 1000,
            max_retries=0,
            last_resort=last_resort,
        )
        stream = result.value
        # Streaming STT is billed by the audio sent, speech or not.
        with contextlib.suppress(LookupError):
            info = registry.get_class(Modality.STT, result.provider).info
            self._stt_pricing = info.pricing_for(result.model)

        # Everything said while there was no stream goes first. Frames arriving
        # meanwhile join the end of the backlog, so the order holds.
        self._stt_opened_at = time.monotonic()
        if self._stt_backlog:
            held_s = self.input_format.duration_ms(len(self._stt_backlog)) / 1000
            self._stt_backlog_from = self._stt_opened_at - held_s
            self._stt_caught_up_at = self._stt_opened_at
        send_by = min(self._stt_opened_at + STT_SEND_S, max(self._stt_opened_at + 0.5, attempt_by))
        while self._stt_backlog:
            chunk = bytes(self._stt_backlog[:STT_BACKLOG_CHUNK])
            del self._stt_backlog[: len(chunk)]
            try:
                await asyncio.wait_for(
                    self._send_to_stt(stream, chunk), max(0.0, send_by - time.monotonic())
                )
            except (ProviderError, TimeoutError) as exc:
                self._stt_backlog[:0] = chunk
                self._stt_stream = stream
                self._on_stt_lost(stream, str(exc) or "took no audio", took_audio=False)
                return
            except asyncio.CancelledError:
                self._stt_stream = stream  # for aclose() to close
                raise

        if self._stt_caught_up_at == self._stt_opened_at:
            self._stt_caught_up_at = time.monotonic()
        self._stt_stream = stream
        self.turn_detector.on_stt_stream()
        self._stt_reader = asyncio.create_task(
            self._stt_read_loop(stream), name=f"stt-{self.call_id}"
        )
        logger.info("call %s: STT open on %s", self.call_id, result.provider)

    async def _send_to_stt(self, stream: STTStream, data: bytes) -> None:
        try:
            async with asyncio.timeout(STT_SEND_S):
                await stream.push_audio(data)
        except TimeoutError:
            raise ProviderError("took no audio", provider=self.stt_chain.active_provider) from None
        self.metrics.add_stt_cost(self.input_format.duration_ms(len(data)) / 1000, self._stt_pricing)

    def _hold_for_stt(self, frame: bytes) -> None:
        """Keep a frame that has no stream to go to, and get one if need be."""
        self._stt_backlog.extend(frame)
        limit = int(STT_BACKLOG_S * self.input_format.bytes_per_second)
        if len(self._stt_backlog) > limit:
            del self._stt_backlog[: len(self._stt_backlog) - limit]
        self._reconnect_stt()

    def _reconnect_stt(self) -> None:
        """Start the next attempt, if it is due.

        Called for every frame without a stream, and by the monitor after a
        failure. Not by the monitor when a long-lived stream ends: a line without
        audio (on hold) would reopen a socket every few seconds only to have it
        closed for idleness again.
        """
        if not self._stt_started or self._stt_connecting:
            return
        if self._stt_giving_up and self._stt_last_try:
            return  # it failed; the monitor ends the call
        # Past the deaf limit it is due now: hang up only on an attempt made now.
        due = self._stt_giving_up and self._stt_deaf_s >= STT_GIVE_UP_S
        self._stt_last_try = False
        if not due and time.monotonic() < self._stt_retry_at:
            return
        self._stt_last_try = self._stt_giving_up
        self._stt_task = asyncio.create_task(self._reopen_stt(), name=f"stt-reopen-{self.call_id}")

    @property
    def _stt_connecting(self) -> bool:
        return self._stt_task is not None and not self._stt_task.done()

    @property
    def _stt_limit_passed(self) -> bool:
        return self._stt_deaf_s >= STT_GIVE_UP_S or self._stt_lost_voice_s >= STT_FLAPPING_VOICE_S

    @property
    def _stt_giving_up(self) -> bool:
        """The limit is passed, and nothing else is going on."""
        # What the agent is saying may finish: a cut-off sentence helps nobody.
        return (
            self._stt_limit_passed
            and not self._pin_capture
            and not self.transferred
            and self.state is SessionState.LISTENING
            and not self.playback.is_draining
        )

    def _count_unheard(self, voice: bool) -> None:
        """One more frame of caller audio while transcription is in doubt."""
        # What is said during PIN entry is not transcribed anyway.
        if not self._stt_in_doubt or self._pin_capture:
            return
        if self._stt_stream is None:
            self._stt_deaf_s += FRAME_MS / 1000
        elif time.monotonic() - self._stt_opened_at >= STT_PROVEN_S:
            self._stt_works()
        elif voice:
            self._stt_lost_voice_s += FRAME_MS / 1000

    def _stt_works(self) -> None:
        self._stt_in_doubt = False
        self._stt_deaf_s = self._stt_lost_voice_s = 0.0
        self._stt_last_try = False

    async def _reopen_stt(self) -> None:
        """Replace the STT stream after a failure, without dropping the call."""
        async with self._lock:
            if self._closed:
                return
            if self._stt_stream is not None:
                self._discard_stt(self._stt_stream)
            try:
                within_s = STT_ATTEMPT_S
                if not self._stt_limit_passed:
                    within_s = min(within_s, STT_GIVE_UP_S - self._stt_deaf_s)
                await self._open_stt(within_s, last_resort=True)
            except AllProvidersFailed as exc:
                logger.error("call %s: STT recovery failed: %s", self.call_id, exc)
                if not self._stt_failures:
                    self.events.emit(EventType.SESSION_ERROR, error=f"STT unavailable: {exc}")
                # Not only the provider that failed last: the primary may be back.
                self.stt_chain.reset_stickiness()
                self._back_off_stt()
            if self._stt_stream is None and self._stt_deaf_s < STT_GIVE_UP_S:
                # Past the voice limit only: what decides is whether a new stream
                # breaks again. One that did not open is an outage, with its own limit.
                self._stt_last_try = False

    def _back_off_stt(self) -> None:
        self._stt_in_doubt = True
        self._stt_failures += 1
        delay = min(STT_MAX_RETRY_S, 0.5 * 2 ** (self._stt_failures - 1))
        self._stt_retry_at = time.monotonic() + delay

    def _discard_stt(self, stream: STTStream) -> None:
        self._stt_stream = None

        async def close() -> None:
            with contextlib.suppress(Exception):
                await stream.stop_stream()

        task = asyncio.create_task(close(), name=f"stt-close-{self.call_id}")
        self._stt_closing.add(task)
        task.add_done_callback(self._stt_closing.discard)

    def _on_stt_lost(self, stream: STTStream, why: str, *, took_audio: bool = True) -> None:
        """The provider dropped a stream we did not close: get another one.

        The next caller frame reconnects (:meth:`_hold_for_stt`). Safe from any
        task, the stream's own reader included: nothing is awaited or cancelled.
        """
        if self._closed or stream is not self._stt_stream:
            return
        provider = self.stt_chain.active_provider
        lived_s = time.monotonic() - self._stt_opened_at
        logger.warning(
            "call %s: STT stream on %s ended after %.1fs: %s", self.call_id, provider, lived_s, why
        )
        self.events.emit(
            EventType.PROVIDER_STREAM_BROKEN, modality=str(Modality.STT), provider=provider, error=why
        )
        self._discard_stt(stream)
        if lived_s >= STT_PROVEN_S:
            self._stt_works()
        elif took_audio and lived_s >= STT_DELIVERED_S:
            self._stt_deaf_s = 0.0
            if self._stt_lost_voice_s - lived_s < STT_FLAPPING_VOICE_S:
                # It was opened for the deaf limit, and has met it.
                self._stt_last_try = False
        self._stt_in_doubt = True
        if lived_s >= STT_MIN_LIFE_S:
            self._stt_failures = 0
        else:
            self.stt_chain.advance()
            self._back_off_stt()

    async def _stt_read_loop(self, stream: STTStream) -> None:
        why = "closed by the provider"
        try:
            async for transcript in stream:
                if self._closed or stream is not self._stt_stream:
                    return
                self._on_transcript(transcript)
        except asyncio.CancelledError:
            raise
        except ProviderError as exc:
            why = str(exc)
        except Exception as exc:  # noqa: BLE001
            logger.exception("call %s: STT reader crashed", self.call_id)
            why = repr(exc)
        self._on_stt_lost(stream, why)

    def _on_transcript(self, transcript: Transcript) -> None:
        if not transcript.is_empty:
            self._stt_works()
        if self._pin_capture:
            return
        if transcript.is_empty:
            # Pass a bare endpoint marker through to the turn detector, but do
            # not publish it as a transcript event - there is nothing to show.
            if transcript.endpoint:
                self.turn_detector.on_transcript(transcript)
            return

        if self._is_agent_echo(transcript.text):
            # The agent hearing itself. Dropped before the turn detector sees
            # it, because once it is in a turn it becomes a question the model
            # is asked to answer.
            self.events.emit(
                EventType.PROVIDER_ERROR,
                modality="stt",
                error="echo suppressed",
                text=transcript.text,
            )
            logger.debug("call %s: dropped an echo transcript", self.call_id)
            return

        self.turn_detector.on_transcript(transcript)
        self.events.emit(
            EventType.USER_TRANSCRIPT_FINAL
            if transcript.is_final
            else EventType.USER_TRANSCRIPT_INTERIM,
            text=transcript.text,
            confidence=round(transcript.confidence, 3),
            language=transcript.language,
            provider=transcript.provider,
        )

        if transcript.language:
            self._maybe_switch_language(transcript.language)

    @property
    def _agent_audible(self) -> bool:
        """Is the caller hearing the agent right now?

        ``played_ms > 0`` rather than a state check alone: the state flips to
        SPEAKING when synthesis starts, which can be a second before any audio
        reaches the caller.
        """
        return self.playback.played_ms > 0 and (
            self.state is SessionState.SPEAKING or self.playback.is_draining
        )

    def _is_agent_echo(self, text: str) -> bool:
        """Is this transcript the agent's own voice coming back?

        The difference between a browser call and a phone call, in one method.

        A browser runs acoustic echo cancellation, so the agent's voice never
        reaches the microphone stream and every transcript really is the
        caller. A PSTN leg has no echo cancellation at all: the agent hears
        itself, Deepgram transcribes it, and - before this check existed - the
        turn detector accumulated it into a caller turn. That turn committed,
        and the model was asked to reply to the agent's own previous sentence.
        The caller hears an answer to something they never said, one beat
        behind the conversation.

        The existing guards did not cover this. ``echo_guard_ms`` and
        ``require_transcript`` decide whether echo may *interrupt*; neither
        stops it becoming a turn.

        Two conditions, both required. The agent has to have been audible
        within ``ECHO_TAIL_MS`` - echo cannot precede the sound that caused it,
        and it arrives late, not instantly. And the words have to substantially
        repeat what the agent has been saying, which is what makes this safe to
        leave on: a caller answering in their own words is never suppressed,
        and a caller who does happen to parrot the agent loses one transcript,
        not the call.
        """
        if not self.config.barge_in.suppress_echo_transcripts:
            return False
        if not self._agent_audible:
            # Not audible now, but echo of what just played is still in flight.
            # Checked live rather than from the stamp alone, because the stamp
            # is written by the inbound audio callback - so a stalled or
            # not-yet-flowing caller stream would silently disable the guard at
            # exactly the moment the agent is talking.
            if self._agent_audible_at is None:
                return False
            if (time.perf_counter() - self._agent_audible_at) * 1000 > ECHO_TAIL_MS:
                return False

        # A question was read out to its end, and people answer in its words.
        if self._reading_back and not self._floor_held and not self._agent_audible:
            return BargeInGate.is_late_echo(text, self._attempted_text)

        # Both the utterance in progress and the one just finished: echo of the
        # final sentence arrives after the agent has already stopped.
        reference = f"{self._attempted_text} {self._recent_agent_text}".strip()
        return BargeInGate.is_echo(text, reference)

    def _maybe_switch_language(self, detected: str) -> None:
        """React to the caller speaking a different language."""
        spec = languages.get(detected)
        if spec.code == self.context.active_language:
            return

        previous = self.context.active_language
        self.context.active_language = spec.code
        self.events.emit(
            EventType.LANGUAGE_DETECTED, language=spec.code, name=spec.name, previous=previous
        )

        if self.config.language.switch_providers_on_detect:
            # TTS picks the new language up on the next utterance (it is passed
            # per-call), so only the voice needs re-resolving - no reconnect.
            self.events.emit(EventType.LANGUAGE_SWITCHED, language=spec.code, name=spec.name)

    # ------------------------------------------------------------------ #
    #  Turn handling
    # ------------------------------------------------------------------ #

    async def _on_turn_committed(
        self, text: str, reason: str, language: str | None, endpoint_ms: float = 0.0
    ) -> None:
        if not text.strip():
            self.turn_detector.reset()
            return

        self.events.emit(
            EventType.TURN_COMPLETED,
            text=text,
            reason=reason,
            endpoint_ms=round(endpoint_ms, 1),
        )

        # Before the caller's line goes into history, not after. The agent
        # spoke first, so its (possibly cut short) turn has to be recorded
        # first - a history that reads caller, caller, agent tells the model
        # the second question is the one still unanswered.
        #
        # `_respond` calls this too, for the paths that do not come through a
        # committed turn. It is idempotent: the second call finds no segments
        # and no task and returns immediately.
        await self._stop_speaking()

        self.context.add_user(
            text,
            language=language or self.context.active_language,
            provider=self.stt_chain.active_provider,
        )
        self.turn_detector.reset()
        self._silence_prompts_sent = 0
        self._voice.clear()
        self._repeats = 0
        self._owed_since = None

        await self._respond(user_text=text, reason=reason, endpoint_ms=endpoint_ms)

    async def _respond(
        self, *, user_text: str | None, reason: str, endpoint_ms: float = 0.0
    ) -> None:
        """Start a new agent response, superseding any in flight."""
        await self._stop_speaking()
        if self._closed:
            return

        self._generation += 1
        generation = self._generation
        self._floor_held = False
        self._reading_back = False
        self.state = SessionState.THINKING
        self.events.emit(EventType.AGENT_THINKING, reason=reason)

        turn = self.metrics.begin_turn(endpoint_ms=endpoint_ms)
        self._response_task = asyncio.create_task(
            self._run_response(generation, turn),
            name=f"response-{self.call_id}-{generation}",
        )

    async def _cancel_response(self) -> None:
        task = self._response_task
        self._response_task = None
        if task and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _stop_speaking(self) -> None:
        """Stop the current reply because a *new* caller turn is starting.

        Barge-in has its own path. This is the one the engine takes when the
        gate declined to interrupt but the turn committed anyway - an
        echo-guarded interruption, a backchannel that turned out to be a real
        question, or a turn that closed while the reply was still rendering.
        It is also the path taken when the caller answers over the tail of a
        reply that has finished generating but not finished playing.

        Two things have to happen here, and neither did before. Both showed up
        on live calls as the agent answering the question *before* the one just
        asked:

        * **Drop the audio the caller has not heard yet.** It belongs to the
          previous question. Left in the buffer it keeps playing over the new
          one until the new reply's first sentence reaches ``_begin_utterance``
          and resets playback - so the caller asks something, hears the tail of
          the last answer, then hears it cut off mid-word.
        * **Write what the caller actually heard into history.**
          ``_cancel_response`` kills the response task inside
          ``_generate_and_speak``, so the ``add_agent`` at the end of
          ``_run_response`` never runs and the reply disappears from the
          history entirely. The model then sees two caller turns back to back
          with nothing in between, and answers the older one again.

        Clear the buffer *before* cancelling: ``played_ms`` has to count only
        what actually reached the transport, and anything still queued here
        never will.
        """
        # Clear first: `played_ms` must count only what actually reached the
        # transport, and anything still queued here never will.
        dropped = self.playback.clear()
        played_ms = self.playback.played_ms

        await self._cancel_response()

        if not self._segments:
            return

        heard = self._heard_text(played_ms)

        if not self._utterance_recorded:
            # Cancelled before anything wrote it to history. Record what the
            # caller got, so the model does not read two questions in a row and
            # conclude the first one is still unanswered.
            #
            # `_utterance_recorded`, not "is a task in flight": segments outlive
            # the turn that produced them, so a reply that finished and was
            # recorded looks identical from `_segments` alone. Superseding a
            # *stalled* reply - one still in THINKING, with no audio of its own
            # yet - would otherwise re-record the previous reply's segments as a
            # second, phantom assistant turn.
            self.context.add_agent(heard, interrupted=True)
            self._utterance_recorded = True
        elif dropped:
            # Already recorded in full, but its tail was still queued and has
            # just been dropped. Correct the record to what was delivered.
            self.context.truncate_last_agent_turn(heard)
        else:
            # Finished and fully delivered - the caller heard all of it.
            return

        # Also drops whatever the media transport has already queued.
        self.events.emit(EventType.AGENT_SPEECH_TRUNCATED, text=heard)

        self._segments = []
        self._pushed_audio_ms = 0.0

    # ------------------------------------------------------------------ #
    #  Generation
    # ------------------------------------------------------------------ #

    async def _run_response(self, generation: int, turn: Any) -> None:
        """LLM → sentences → TTS, with tool-call round trips.

        While a question of the platform is open (:attr:`question_gate`), that question
        is the only one: what a model says is not spoken, whichever model it is, and a
        plain answer goes to the platform without asking the model first.
        """
        started = time.perf_counter()
        gate, settled = self.question_gate, 0
        try:
            for iteration in range(MAX_TOOL_ITERATIONS):
                if gate and gate.about_to_ask:
                    break  # it is spoken as soon as this reply is over
                waiting = bool(gate and gate.waiting and settled < MAX_SETTLED)
                if gate and gate.answered and settled < MAX_SETTLED:
                    settled += 1
                    await self._settle_question(generation, turn)
                    if generation != self._generation or self._closed:
                        return
                    continue
                # Force a spoken answer on the final iteration - a model stuck
                # in a tool loop must not leave the caller in silence.
                tools = self.tools.schemas() if iteration < MAX_TOOL_ITERATIONS - 1 else None

                spoken, tool_calls = await self._generate_and_speak(
                    generation, turn, tools, muted=waiting
                )
                if generation != self._generation:
                    return

                if not tool_calls and waiting:
                    settled += 1
                    await self._settle_question(generation, turn)
                    if generation != self._generation or self._closed:
                        return
                    continue

                if not tool_calls:
                    if spoken:
                        self.context.add_agent(
                            spoken,
                            provider=self.tts_chain.active_provider,
                            latency_ms=turn.response_ms,
                        )
                        self._utterance_recorded = True
                    break

                self.context.add_agent(
                    spoken, tool_calls=tool_calls, provider=self.tts_chain.active_provider
                )
                self._utterance_recorded = True
                await self._run_tools(tool_calls, generation, turn)
                if generation != self._generation or self._closed:
                    return

            turn.llm_total_ms = (time.perf_counter() - started) * 1000

        except asyncio.CancelledError:
            raise
        except AllProvidersFailed as exc:
            logger.error("call %s: every provider failed: %s", self.call_id, exc)
            self.events.emit(EventType.SESSION_ERROR, error=str(exc))
            await self._speak_fallback_apology(generation)
        except Exception as exc:  # noqa: BLE001
            logger.exception("call %s: response generation failed", self.call_id)
            self.events.emit(EventType.SESSION_ERROR, error=str(exc))
            await self._speak_fallback_apology(generation)
        finally:
            if generation == self._generation:
                self.metrics.end_turn()
                self.state = SessionState.LISTENING
                self.barge_in.arm()
                if self._pending_hangup:
                    await self._finish_hangup()

    async def _settle_question(self, generation: int, turn: Any) -> None:
        """Let the platform act on the answer to its question, as if the model had asked for it."""
        call = ToolCall(id=f"call_{uuid.uuid4().hex[:24]}", name=self.question_gate.SETTLE, arguments={})
        self.context.add_agent("", tool_calls=[call])
        await self._run_tools([call], generation, turn)

    async def _generate_and_speak(
        self, generation: int, turn: Any, tools: list[dict[str, Any]] | None, *, muted: bool = False
    ) -> tuple[str, list[ToolCall]]:
        """Stream one LLM completion, synthesising sentences as they complete.

        ``muted``: only its tool calls count. Its words are neither spoken nor kept.
        """
        chunker = SentenceChunker()
        collected: list[str] = []
        guard = self.speech_guard
        if guard is not None:
            guard.begin()
        allowed: list[str] = []

        def said() -> str:
            """What goes into history: never a sentence the guard has stopped."""
            return "".join(collected) if guard is None else " ".join(allowed)

        def speak(sentence: str) -> None:
            if guard is not None:
                sentence, stopped = guard.check(sentence, self.context.active_language)
                if stopped:
                    logger.warning("call %s: a sentence was not spoken: %s", self.call_id, stopped)
                    self.events.emit(EventType.AGENT_SPEECH_STOPPED, reason=stopped)
                if sentence:
                    allowed.append(sentence)
            self._enqueue_speech(queue, sentence, generation, turn)

        tool_calls: list[ToolCall] = []
        first_token_at: float | None = None
        turn_start = turn.committed_at

        messages = self.context.messages_for_llm(extra_system=self._language_directive())

        # Sentences are handed to the pipeline as the model produces them, so
        # synthesis of sentence N overlaps generation of sentence N+1.
        queue = self._begin_pipeline()
        writer = asyncio.create_task(
            self._playback_writer(queue, generation, turn), name=f"playback-{self.call_id}"
        )

        async for delta, provider in self.llm_chain.stream(
            lambda p, link: p.stream(
                messages,
                temperature=self.config.temperature,
                max_tokens=self.config.effective_max_tokens,
                tools=tools,
            )
        ):
            if generation != self._generation or self._closed:
                return said(), tool_calls

            assert isinstance(delta, LLMDelta)

            if delta.text:
                if first_token_at is None:
                    first_token_at = time.perf_counter()
                    turn.llm_ttft_ms = (first_token_at - turn_start) * 1000
                    turn.llm_provider = provider
                    # Record the model too - pricing is per-model, so cost
                    # attribution is wrong without it.
                    turn.llm_model = self._model_for(provider) or ""
                    self.events.emit(
                        EventType.LATENCY_SAMPLE,
                        stage="llm_ttft",
                        ms=round(turn.llm_ttft_ms, 1),
                        provider=provider,
                    )
                if muted:
                    continue
                collected.append(delta.text)
                for sentence in chunker.push(delta.text):
                    speak(sentence)

            if delta.tool_call:
                tool_calls.append(delta.tool_call)

        if generation != self._generation:
            self._cancel_synthesis(writer)
            return said(), tool_calls

        if remainder := chunker.flush():
            speak(remainder)

        # Signal end-of-utterance and wait for every sentence to reach playback,
        # so the caller hears the whole reply before the turn is considered done.
        try:
            queue.put_nowait(None)
            await writer
        except asyncio.CancelledError:
            raise
        finally:
            self._cancel_synthesis(writer)

        # Provider-reported usage is authoritative for cost; the streaming path
        # only surfaces it on some providers, so estimate when it is absent.
        text = "".join(collected)
        self._record_llm_usage(text, messages, turn)

        return said(), tool_calls

    def _model_for(self, provider: str) -> str | None:
        """The configured model id for whichever LLM link is serving."""
        for link in self.config.llm.links:
            if link.provider == provider:
                return link.model
        return None

    def _language_directive(self) -> str | None:
        """Nudge the model when the caller switched language mid-call.

        A language we can hear but not speak (Assamese, Bodo, ...) gets an
        explicit "reply in Hindi" instead: left alone, the model answers in the
        caller's language and the TTS reads that script with a Hindi voice.
        """
        active = self.context.active_language
        if not active:
            return None
        spec = languages.get(active)
        reply = languages.get(languages.spoken_language(active))
        if reply.code != spec.code:
            return (
                f"The caller is speaking {spec.name}. Understand them, but reply in "
                f"{reply.name}: this line cannot speak {spec.name} aloud."
            )
        if active == self.config.language.output_language:
            return None
        return f"The caller is currently speaking {spec.name}. Reply in {spec.name}."

    def _record_llm_usage(self, text: str, messages: list[Any], turn: Any) -> None:
        prompt_chars = sum(len(m.content) for m in messages)
        usage = Usage(
            prompt_tokens=prompt_chars // 4,
            completion_tokens=max(1, len(text) // 4),
        )
        turn.usage = turn.usage + usage
        self.context.record_usage(usage)

        provider_id = self.llm_chain.active_provider
        if provider_id:
            with contextlib.suppress(LookupError):
                info = registry.get_class(Modality.LLM, provider_id).info
                self.metrics.add_llm_cost(usage, info.pricing_for(turn.llm_model or None))

    # ------------------------------------------------------------------ #
    #  Speech pipeline
    # ------------------------------------------------------------------ #
    #
    # Sentences are synthesised CONCURRENTLY and played STRICTLY IN ORDER.
    #
    # Synthesising serially - render sentence 1, then render sentence 2 - sounds
    # broken with any provider whose time-to-first-byte is comparable to the
    # audio it returns. A short opening sentence produces perhaps 500 ms of
    # audio, so if the next request takes 1.3 s the caller hears the agent stop
    # dead for 800 ms between every sentence. That was the "stopping and
    # jittering mid-reply" reported from a live call.
    #
    # Overlapping the requests keeps the playback buffer fed: sentence N+1 is
    # already being rendered while sentence N plays. Ordering is preserved by
    # queueing the *tasks* in creation order and having a single writer await
    # them one at a time.

    async def _speak_text(self, text: str, generation: int, turn: Any) -> None:
        """Chunk ``text`` into sentences and speak it through the pipeline."""
        if not text.strip():
            return

        chunker = SentenceChunker()
        queue = self._begin_pipeline()

        writer = asyncio.create_task(
            self._playback_writer(queue, generation, turn), name=f"playback-{self.call_id}"
        )
        try:
            for sentence in chunker.push(text):
                self._enqueue_speech(queue, sentence, generation, turn)
            if remainder := chunker.flush():
                self._enqueue_speech(queue, remainder, generation, turn)
            queue.put_nowait(None)
            await writer
        finally:
            self._cancel_synthesis(writer)

    def _begin_pipeline(self) -> "asyncio.Queue[SpeechItem | None]":
        """Create a fresh, privately-owned synthesis queue.

        The queue is *returned* rather than stored on the session, and each
        writer is handed its own. An earlier version kept it in an attribute
        that the writer re-read every iteration - so starting a new utterance
        swapped the queue underneath a still-running writer, and two writers
        raced on it. Items were consumed by the wrong writer, failed its
        generation check, and were dropped: the agent went completely silent on
        a live call.
        """
        self._synth_tasks = []
        return asyncio.Queue()

    def _begin_utterance(self) -> None:
        self.state = SessionState.SPEAKING
        # Keep what was just said. Echo of the last sentence arrives after the
        # agent has stopped, so `_is_agent_echo` needs the previous utterance
        # as well as the current one to recognise it.
        if previous := self._attempted_text:
            self._recent_agent_text = previous
        self._segments = []
        self._pushed_audio_ms = 0.0
        self._utterance_recorded = False
        self._synthesis_failed = False
        self._held_answer = None
        self._repeated, self._repeat_next = self._repeat_next, None
        self.playback.reset()
        self.barge_in.arm()
        self.events.emit(EventType.AGENT_SPEECH_STARTED)

    def _enqueue_speech(
        self,
        queue: "asyncio.Queue[SpeechItem | None]",
        text: str,
        generation: int,
        turn: Any,
    ) -> None:
        """Start synthesising a sentence now; playback order is preserved."""
        clean = strip_markup(text)
        if not clean or generation != self._generation or self._closed:
            return

        if self.state is not SessionState.SPEAKING:
            self._begin_utterance()

        # Register the segment *before* synthesising. A barge-in during the very
        # first sentence must still leave a record of what the agent was saying.
        segment: dict[str, Any] = {"text": clean, "audio_ms": 0.0}
        self._segments.append(segment)
        self.events.emit(EventType.AGENT_TRANSCRIPT, text=clean, partial=True)

        # Each sentence gets its own channel so the writer can forward audio the
        # instant it arrives. Collecting a whole sentence before playing any of
        # it would add its full synthesis time to time-to-first-audio - exactly
        # the latency this pipeline exists to remove.
        channel: asyncio.Queue[tuple[bytes, str] | None] = asyncio.Queue()
        task = asyncio.create_task(self._synthesise(clean, generation, channel))
        self._synth_tasks.append(task)
        # Queued in creation order — this is what keeps playback sequential.
        queue.put_nowait((segment, channel, task))

    async def _synthesise(
        self,
        text: str,
        generation: int,
        out: asyncio.Queue[tuple[bytes, str] | None],
    ) -> None:
        """Render one sentence, streaming PCM into ``out``. Never raises."""
        async with self._synth_limit:
            try:
                voice = VoiceSettings.from_config(self.config.voice)
                # The language we *speak* - Hindi for one we only understand.
                language = languages.spoken_language(
                    self.context.active_language or self.config.language.output_language
                )

                async for chunk, provider in self.tts_chain.stream(
                    lambda p, link: p.stream(text, voice=voice, language=language)
                ):
                    if generation != self._generation or self._closed:
                        break
                    if not chunk.data:
                        continue
                    data = chunk.data
                    if chunk.fmt.sample_rate != self.output_format.sample_rate:
                        data = convert(data, chunk.fmt, self.output_format)
                    await out.put((data, provider))

                self._record_tts_usage(text)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                # One failed sentence should cost that sentence, not the call.
                self._synthesis_failed = True
                logger.warning("call %s: synthesis failed: %s", self.call_id, exc)
                self.events.emit(EventType.PROVIDER_ERROR, modality="tts", error=str(exc))
            finally:
                # put_nowait, not await put: during cancellation an awaited put
                # can re-raise CancelledError before the sentinel lands, and the
                # writer would then wait on this channel forever.
                out.put_nowait(None)

    async def _playback_writer(
        self,
        queue: "asyncio.Queue[SpeechItem | None]",
        generation: int,
        turn: Any,
    ) -> None:
        """Forward synthesised audio to playback: streamed within a sentence,
        strictly ordered across sentences."""
        while True:
            item = await queue.get()
            if item is None:
                return

            segment, channel, _task = item

            while True:
                piece = await channel.get()
                if piece is None:
                    break
                if generation != self._generation or self._closed:
                    return

                data, provider = piece
                # Latency is measured when audio reaches playback, not when the
                # provider responded - that is what the caller experiences.
                if not turn.response_ms:
                    now = time.perf_counter()
                    turn.response_ms = (now - turn.committed_at) * 1000
                    turn.tts_ttfb_ms = max(0.0, turn.response_ms - turn.llm_ttft_ms)
                    turn.tts_provider = provider
                    self.events.emit(
                        EventType.LATENCY_SAMPLE,
                        stage="response",
                        ms=round(turn.response_ms, 1),
                        provider=provider,
                    )

                self.playback.push(data)
                duration_ms = self.output_format.duration_ms(len(data))
                self._pushed_audio_ms += duration_ms
                segment["audio_ms"] += duration_ms

    def _cancel_synthesis(self, writer: asyncio.Task[Any] | None = None) -> None:
        """Tear down in-flight synthesis (barge-in, supersede, shutdown)."""
        if writer and not writer.done():
            writer.cancel()
        for task in self._synth_tasks:
            if not task.done():
                task.cancel()
        self._synth_tasks = []

    def _heard_text(self, played_ms: float) -> str:
        """Reconstruct what the caller actually heard from ``played_ms`` of audio.

        Walks the utterance segment by segment against their real synthesised
        durations, so the cut lands on the sentence the caller was actually
        hearing rather than a flat proportion of the whole reply.
        """
        remaining = played_ms
        heard: list[str] = []

        for segment in self._segments:
            audio_ms = segment["audio_ms"]
            if audio_ms <= 0:
                # Nothing was synthesised for this segment before the cut.
                break
            if remaining >= audio_ms:
                heard.append(segment["text"])
                remaining -= audio_ms
                continue
            heard.append(truncate_at_played(segment["text"], remaining / audio_ms))
            break

        return " ".join(part for part in heard if part).strip()

    @property
    def _attempted_text(self) -> str:
        return " ".join(s["text"] for s in self._segments).strip()

    def _record_tts_usage(self, text: str) -> None:
        provider_id = self.tts_chain.active_provider
        if not provider_id:
            return
        with contextlib.suppress(LookupError):
            info = registry.get_class(Modality.TTS, provider_id).info
            self.metrics.add_tts_cost(len(text), info.pricing_for(None))

    # ------------------------------------------------------------------ #
    #  Tools
    # ------------------------------------------------------------------ #

    async def _run_tools(self, calls: list[ToolCall], generation: int, turn: Any) -> None:
        started = time.perf_counter()

        # Speak a filler so the line does not go silent during a slow lookup.
        gate = self.question_gate
        for call in calls:
            if gate and gate.waiting and call.name != gate.SETTLE:
                continue
            if filler := self.tools.filler_for(call.name):
                await self._speak_text(filler, generation, turn)
                break

        for call in calls:
            if generation != self._generation or self._closed:
                return

            tool_name = self.tools.configured_name(call.name)
            self.events.emit(
                EventType.TOOL_CALL_STARTED, tool=tool_name, arguments=call.arguments
            )
            result = await self.tools.execute(call)

            self.events.emit(
                EventType.TOOL_CALL_COMPLETED if result.ok else EventType.TOOL_CALL_FAILED,
                tool=tool_name,
                duration_ms=round(result.duration_ms, 1),
                ok=result.ok,
                error=result.error,
            )
            self.context.add_tool_result(call.id, tool_name, result.content)

            if result.transfers_call:
                self.status = CallStatus.TRANSFERRED
                self.transferred = True
                self.events.emit(EventType.CALL_TRANSFERRED, destination=call.arguments)
            if result.ends_call:
                # Deferred: the closing sentence must finish playing first.
                self._pending_hangup = True

        turn.tool_ms = (time.perf_counter() - started) * 1000

    # ------------------------------------------------------------------ #
    #  Barge-in
    # ------------------------------------------------------------------ #

    async def _handle_barge_in(self, reason: str) -> None:
        """Stop the agent immediately and record what the caller actually heard."""
        # A reply is usually generated faster than it plays, so the state is back
        # to LISTENING while the caller still hears it.
        if (
            self.state not in (SessionState.SPEAKING, SessionState.THINKING)
            and not self.playback.is_draining
        ):
            return

        dropped = self.playback.clear()
        played_ms = self.playback.played_ms

        # Grab the turn *before* cancelling. The response task's finally block
        # calls end_turn(), so after cancellation current_turn is already None
        # and the interruption would never be recorded - the transcript showed
        # interrupted turns while the metrics reported zero. A reply that is only
        # playing out has ended its turn already; it is the latest one.
        interrupted_turn = self.metrics.current_turn or (
            self.metrics.turns[-1] if self.metrics.turns else None
        )

        await self._cancel_response()

        # History must record what the caller *heard*, not what was generated.
        # Otherwise the model assumes information landed that never did, and
        # the next turn references it.
        heard = self._heard_text(played_ms)
        fraction = (played_ms / self._pushed_audio_ms) if self._pushed_audio_ms else 0.0

        if self._segments and self._utterance_recorded:
            self.context.truncate_last_agent_turn(heard)
        elif self._segments:
            self.context.add_agent(heard, interrupted=True)
            self._utterance_recorded = True

        if interrupted_turn is not None:
            interrupted_turn.interrupted = True
        self.metrics.end_turn()

        self.events.emit(
            EventType.USER_INTERRUPTED_AGENT,
            reason=reason,
            played_ms=round(played_ms, 1),
            dropped_bytes=dropped,
            heard_fraction=round(fraction, 3),
        )
        self.events.emit(EventType.AGENT_SPEECH_TRUNCATED, text=heard)

        self._segments = []
        self._pushed_audio_ms = 0.0
        self._pending_hangup = False
        self.state = SessionState.LISTENING

    # ------------------------------------------------------------------ #
    #  Public speech API
    # ------------------------------------------------------------------ #

    async def say(
        self,
        text: str,
        *,
        interruptible: bool = True,
        delivered_event: EventType | None = None,
    ) -> None:
        """Speak a fixed line (greeting, silence prompt, closing message).

        With ``interruptible=False`` the caller can neither cut the line short
        nor start a new turn until it has *played*; what they say meanwhile is
        answered afterwards. ``delivered_event`` is emitted once such a line has
        been played in full, and never if any of it was lost.
        """
        if self._closed or not text.strip():
            return

        await self._cancel_response()
        self._generation += 1
        generation = self._generation
        turn = self.metrics.begin_turn()

        self._floor_held = not interruptible
        self._reading_back = delivered_event is EventType.READBACK_DELIVERED

        async def _run() -> None:
            spoken = False
            try:
                await self._speak_text(text, generation, turn)
                if generation == self._generation:
                    self.context.add_agent(text, provider=self.tts_chain.active_provider)
                    self._utterance_recorded = True
                    spoken = (
                        bool(self._segments)
                        and not self._synthesis_failed
                        and all(s["audio_ms"] > 0 for s in self._segments)
                    )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.exception("call %s: failed to speak fixed line", self.call_id)
                self.events.emit(EventType.SESSION_ERROR, error=str(exc))
            finally:
                if generation == self._generation:
                    self.metrics.end_turn()
                    self.state = SessionState.LISTENING
                    self.barge_in.arm()
                    if not interruptible:
                        self._floor_task = asyncio.create_task(
                            self._release_floor(generation, delivered_event if spoken else None),
                            name=f"floor-{self.call_id}",
                        )
                    if self._pending_hangup:
                        await self._finish_hangup()

        self._response_task = asyncio.create_task(_run(), name=f"say-{self.call_id}-{generation}")
        await asyncio.shield(self._response_task)

    async def _release_floor(self, generation: int, delivered_event: EventType | None) -> None:
        """Let the caller back in once a non-interruptible line has played."""
        # Bounded, so a transport that stopped reading cannot mute the caller.
        await self._drain_playback()
        if generation != self._generation:
            return
        played = not self.playback.is_draining
        self._floor_held = False

        if delivered_event and played:
            await asyncio.sleep(TRANSPORT_QUEUE_S)
            if not self._caller_gone:
                self.events.emit(delivered_event)

    async def _speak_fallback_apology(self, generation: int) -> None:
        """Last resort when every provider in a chain is down.

        Better than silence: the caller hears something and can react, and the
        call stays open long enough for a fallback provider's breaker to reset.
        """
        if generation != self._generation or self._closed:
            return
        message = "I'm sorry, I'm having trouble hearing you right now. Could you say that again?"
        with contextlib.suppress(Exception):
            turn = self.metrics.current_turn or self.metrics.begin_turn()
            await self._speak_text(message, generation, turn)
            self.context.add_agent(message)
            self._utterance_recorded = True

    # ------------------------------------------------------------------ #
    #  Silence & hangup
    # ------------------------------------------------------------------ #

    async def _monitor_loop(self) -> None:
        """Watch for a silent caller and for the maximum call duration."""
        while not self._closed:
            await asyncio.sleep(0.5)
            try:
                if await self._monitor_tick():
                    return
            except Exception:  # noqa: BLE001
                # Keep watching: this loop is also what ends an endless call.
                logger.exception("call %s: monitor tick failed", self.call_id)

    async def _monitor_tick(self) -> bool:
        """One look at the clocks. True once the call has been ended."""
        cfg = self.config.turn_detection

        # The limit applies to the conversation; while the phone rings it is
        # only a backstop.
        ringing_s = (self.answered_at or 0.0) - self.metrics.started_at
        if self.metrics.duration_s - max(0.0, ringing_s) >= self.config.max_call_duration_s:
            logger.info("call %s: max duration reached", self.call_id)
            await self.end_call("max_duration")
            return True

        if self.answered_at is None:
            return False

        if await self._check_hearing():
            return True

        if self._pin_capture:
            if time.monotonic() - self._pin_active_at >= PIN_CAPTURE_LIMIT_S:
                logger.warning("call %s: PIN capture was never ended; ending it", self.call_id)
                self.set_pin_capture(False)
                self.events.emit(EventType.PIN_CAPTURE_EXPIRED)
            self.turn_detector.mark_agent_active()
            return False

        # Caller silence counts from when the agent stopped talking, not from
        # session creation: outbound sessions start while the phone rings, and a
        # long greeting can outlast the window.
        if self.state is not SessionState.LISTENING or self.playback.is_draining:
            self.turn_detector.mark_agent_active()
            return False
        self.turn_detector.mark_agent_active(self.playback.drained_at)
        if self.turn_detector.has_pending_text:
            return False

        idle_ms = self.turn_detector.idle_ms()
        if self._owed_since is not None:
            # Noise keeps the idle clock at zero, but they did say something and
            # are waiting for the agent.
            since = max(self._owed_since, self.playback.drained_at)
            idle_ms = max(idle_ms, (time.monotonic() - since) * 1000)
        if idle_ms < cfg.silence_timeout_ms:
            return False
        self._owed_since = None

        if self._silence_prompts_sent >= cfg.max_silence_prompts:
            logger.info("call %s: caller unresponsive, hanging up", self.call_id)
            self.events.emit(EventType.SILENCE_TIMEOUT, action="hangup")
            await self.end_call("silence_timeout")
            return True

        prompts = cfg.silence_prompts or ["Are you still there?"]
        prompt = prompts[self._silence_prompts_sent % len(prompts)]
        self._silence_prompts_sent += 1
        self.events.emit(
            EventType.SILENCE_TIMEOUT, action="prompt", attempt=self._silence_prompts_sent
        )
        # Reset the idle clock so the next prompt is a full window away.
        self.turn_detector.reset()
        await self._say_unless_superseded(prompt)
        return False

    async def _check_hearing(self) -> bool:
        """End a call nobody can transcribe any more. True once it has ended."""
        if self._stt_stream is not None or self._stt_connecting or self.transferred:
            return False
        if not (self._stt_giving_up and self._stt_last_try):
            if self._stt_failures or self._stt_limit_passed:
                self._reconnect_stt()
            return False
        await self._end_unheard(
            f"no words; {self._stt_deaf_s:.0f} s without a stream, {self._stt_lost_voice_s:.0f} s of voice into broken ones"
        )
        return True

    async def _end_unheard(self, why: str) -> None:
        """Tell the caller that they cannot be heard, and end the call as failed."""
        if self.state is SessionState.ENDING or self._closed:
            return
        logger.error("call %s: the caller cannot be heard, hanging up: %s", self.call_id, why)
        self.events.emit(EventType.SESSION_ERROR, error=f"STT unavailable: {why}", fatal=True)
        language = self.context.active_language or self.config.language.output_language
        await self._hang_up("stt_unavailable", cannot_hear(language), CallStatus.FAILED)

    async def _say_unless_superseded(self, text: str, *, interruptible: bool = True) -> None:
        """:meth:`say`, for a caller that must outlive the line.

        The caller speaking cancels the line, and ``say()`` passes that on as a
        ``CancelledError`` that looks like our own cancellation but is not.
        """
        try:
            await self.say(text, interruptible=interruptible)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if self._closed or (task is not None and task.cancelling()):
                raise

    async def end_call(self, reason: str = "completed") -> None:
        """Speak the closing message (if any), then hang up."""
        if self.state is SessionState.ENDING or self._closed:
            return
        await self._hang_up(reason, self.config.end_call_message, CallStatus.COMPLETED)

    async def _hang_up(self, reason: str, message: str, status: CallStatus) -> None:
        self.state = SessionState.ENDING
        if not self.transferred:
            self.status = status

        if message:
            with contextlib.suppress(Exception):
                await self._say_unless_superseded(message, interruptible=False)
                await self._drain_playback()

        self.events.emit(EventType.CALL_ENDED_BY_AGENT, reason=reason)
        await self.aclose()

    async def _finish_hangup(self) -> None:
        """Complete a hangup requested by the ``end_call`` tool."""
        self._pending_hangup = False
        await self._drain_playback()
        await self.end_call("agent_requested")

    async def _drain_playback(self) -> None:
        """Wait for queued audio to finish so the last sentence is not clipped."""
        deadline = time.monotonic() + self.playback.pending_ms / 1000 + 5.0
        while self.playback.is_draining and time.monotonic() < deadline:
            await asyncio.sleep(0.05)

    # ------------------------------------------------------------------ #
    #  Observability
    # ------------------------------------------------------------------ #

    def _on_chain_event(self, event: str, payload: dict[str, Any]) -> None:
        """Bridge provider-chain callbacks onto the session event bus."""
        mapping = {
            "provider.failover": EventType.PROVIDER_FAILOVER,
            "provider.error": EventType.PROVIDER_ERROR,
            "provider.timeout": EventType.PROVIDER_TIMEOUT,
            "provider.skipped": EventType.PROVIDER_SKIPPED,
            "provider.ttfb": EventType.PROVIDER_TTFB,
            "provider.stream_broken": EventType.PROVIDER_STREAM_BROKEN,
        }
        if event_type := mapping.get(event):
            self.events.emit(event_type, **payload)
        if event == "provider.failover":
            self.metrics.record_failover(payload.get("modality", "unknown"))
        if event == "provider.stream_broken" and payload.get("modality") == str(Modality.TTS):
            # The chain ends a broken stream quietly; the sentence was cut short.
            self._synthesis_failed = True

    def snapshot(self) -> dict[str, Any]:
        """Live state for the monitoring dashboard."""
        return {
            "call_id": self.call_id,
            "state": self.state.value,
            "status": str(self.status),
            "agent": self.config.name,
            "phone_number": self.phone_number,
            "duration_s": round(self.metrics.duration_s, 1),
            "language": self.context.active_language,
            "turns": len(self.metrics.turns),
            "providers": {
                "stt": self.stt_chain.active_provider,
                "tts": self.tts_chain.active_provider,
                "llm": self.llm_chain.active_provider,
            },
            "model": self.config.llm.primary.model,
            "metrics": self.metrics.summary(),
            "transcript": [e.to_dict() for e in self.context.transcript],
        }
