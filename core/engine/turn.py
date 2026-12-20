"""Turn detection and barge-in arbitration.

Two decisions live here, and they are the ones a caller actually feels:

**"Has the caller finished speaking?"** Answer too early and you cut people off
mid-sentence; too late and the agent feels sluggish. The detector fuses three
signals - the provider's own endpoint marker (fastest and most reliable when
present), our VAD's silence timer, and whether the transcript reads like a
finished sentence. A trailing "so I was wondering if you could" gets a longer
grace period than a clean "yes, that works."

**"Was that an interruption or a backchannel?"** People say "mm-hm" and "right"
while listening; stopping the agent every time is worse than not supporting
barge-in at all. The gate requires sustained speech, and filters known
backchannel words across the configured languages.
"""

from __future__ import annotations

import logging
import re
import time
import unicodedata
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum

from core.config.schemas import BargeInConfig, TurnDetectionConfig
from core.engine.vad import VADResult, VADState
from core.providers.base import Transcript

logger = logging.getLogger(__name__)

#: Sentence-final punctuation across the supported scripts (Latin, CJK, Arabic,
#: Devanagari). A transcript ending in one of these is treated as complete.
_TERMINAL_PUNCTUATION = frozenset(".!?。！？…۔؟।॥")

#: Single words that genuinely end a turn on their own. Replaces a blanket
#: "three words or fewer is finished" rule, which was calling "twelve thirty",
#: "Ravi Kumar" and "415 555" complete and giving them the short window - the
#: caller reading out a number then being cut off after the first group.
#:
#: An allowlist rather than nothing at all: STT does not reliably punctuate a
#: bare acknowledgement, and making the agent sit through the full
#: incomplete-sentence window after "okay" is its own bug. Mirrors the
#: multilingual set in :attr:`BargeInConfig.backchannel_phrases`.
_SHORT_COMPLETE_WORDS = frozenset(
    {
        "yes", "yeah", "yep", "yup", "no", "nope", "nah", "ok", "okay",
        "sure", "right", "correct", "exactly", "perfect", "thanks",
        "是", "对", "好", "不", "हाँ", "नहीं", "sí", "no", "oui", "non",
        "ja", "nein", "نعم", "لا",
        # Indian languages - yes / no / okay, romanised and native.
        "haan", "haanji", "nahi", "nahin", "ji", "achha", "accha", "theek",
        "हां", "जी", "अच्छा", "ठीक", "aamaa", "illa", "sari", "ஆமா", "இல்லை",
        "சரி", "avunu", "ledu", "sare", "అవును", "లేదు", "సరే", "হ্যাঁ", "না",
        "ঠিক", "हो", "नाही", "ಹೌದು", "ಇಲ್ಲ", "ಸರಿ", "അതെ", "ഇല്ല", "ശരി",
        "હા", "ના", "ਹਾਂ", "ਨਹੀਂ",
    }
)

#: Words that commonly *precede* more speech. Ending a turn right after one of
#: these usually means we cut the caller off.
_CONTINUATION_WORDS = frozenset(
    {
        "and", "but", "or", "so", "because", "if", "when", "that", "which",
        "the", "a", "an", "to", "for", "with", "my", "your", "is", "was",
        "i", "we", "it", "they", "can", "could", "would", "should",
    }
)


class TurnState(str, Enum):
    #: Nobody is speaking.
    IDLE = "idle"
    #: The caller is speaking.
    USER_SPEAKING = "user_speaking"
    #: The caller stopped; we are deciding whether the turn is over.
    AWAITING_ENDPOINT = "awaiting_endpoint"
    #: Turn closed, handed to the LLM.
    COMMITTED = "committed"


@dataclass
class TurnDecision:
    """Outcome of one evaluation tick."""

    should_commit: bool = False
    #: Full caller utterance for this turn.
    text: str = ""
    #: Why the turn closed - surfaced in the monitor for tuning.
    reason: str = ""
    #: Detected locale, when STT reported one.
    language: str | None = None
    duration_ms: float = 0.0
    #: The caller's last voiced frame → this commit, VAD hangover included.
    #: 0 when the VAD never heard the turn (a caller below its threshold).
    endpoint_ms: float = 0.0
    #: When the first and the last word of :attr:`text` arrived.
    first_word_at: float = 0.0
    last_word_at: float = 0.0
    #: The caller's last voiced frame → the final transcript. None if unknown:
    #: no final, no voice, or a voice still going when it came.
    stt_lag_ms: float | None = None


@dataclass
class TurnDetector:
    """Decides when the caller's turn is complete."""

    config: TurnDetectionConfig
    state: TurnState = TurnState.IDLE
    #: Is this text only a listening noise ("haan")?
    is_backchannel: Callable[[str], bool] | None = None

    _final_segments: list[str] = field(default_factory=list)
    _interim: str = ""
    _language: str | None = None
    _turn_started_at: float = 0.0
    #: Wall clock, not zero. `idle_ms()` counts from here, and it is only
    #: assigned once the caller actually speaks - so a literal 0.0 meant every
    #: call began with `idle_ms()` returning the machine's uptime. The monitor
    #: loop compared that against `silence_timeout_ms` on its first tick and
    #: fired "Are you still there?" a few seconds into every single call,
    #: before the caller had said a word. Matches `_last_audio_at` below,
    #: which had it right.
    _last_speech_at: float = field(default_factory=lambda: time.monotonic())
    #: When the agent was last audible. `idle_ms()` counts from whichever of
    #: this and `_last_speech_at` is more recent, so ring time and the agent's
    #: own greeting/replies never count as caller silence. Kept apart from
    #: `_last_speech_at` because endpointing reads that one.
    _agent_active_at: float = field(default_factory=lambda: time.monotonic())
    _last_audio_at: float = field(default_factory=lambda: time.monotonic())
    _provider_endpoint: bool = False
    #: Live VAD verdict. Tracked separately from ``state`` because the two can
    #: legitimately disagree - see :meth:`evaluate`.
    _vad_speech: bool = False
    _endpoint_pending_since: float | None = None
    _last_commit_at: float = 0.0
    #: Silence since we started waiting, counted in *audio* rather than wall
    #: clock. Endpointing decides how long a caller has been quiet, and the
    #: only thing that actually knows that is the audio. The wall clock agrees
    #: on a healthy live call and diverges exactly when it matters least to be
    #: wrong - a stalled event loop, a burst of buffered frames.
    _audio_silence_ms: float = 0.0
    #: Previous value of the VAD's own silence accumulator, so we can take
    #: deltas off it rather than duplicating the frame arithmetic.
    _last_vad_silence_ms: float = 0.0
    #: True while the VAD is inside its hangover window - still reporting
    #: speech, but only because silence has not yet run long enough to close
    #: the run. The caller has stopped; our own timer has not caught up.
    #: Distinguished from real speech so the commit reason stays honest.
    _vad_hangover: bool = False
    #: Last frame of this turn that sounded like speech. Unlike
    #: `_last_speech_at` it does not advance during the hangover.
    _last_voiced_at: float | None = None
    _voice_now: bool = False
    _first_word_at: float = 0.0
    _last_word_at: float = 0.0
    #: The current STT stream sends words while the caller is still speaking.
    _streams_interims: bool = False
    _stt_lag_ms: float | None = None

    #: How long to wait for VAD to agree before acting on a provider endpoint
    #: anyway. Covers a caller whose speech sits below our energy threshold, and
    #: the reverse case where background noise keeps VAD latched on.
    VAD_DISAGREEMENT_GRACE_MS: float = 400.0

    #: A lone "haan" with voice but no new words after it for this long is over:
    #: the voice is noise, each burst of which cancels the provider's endpoint.
    #: Only then. Anybody else may be pausing, or their digits joining into one
    #: word, and is left to finish.
    LONE_BACKCHANNEL_MS: float = 2_000.0
    #: The same for an STT that sends only finals: a whole sentence may follow,
    #: and its words come only once it is over.
    LONE_BACKCHANNEL_FINALS_ONLY_MS: float = 8_000.0

    #: After committing a turn, how long a provider endpoint alone is not
    #: trusted to commit another. Stops one continuous utterance being
    #: chopped into several turns by the provider's own segmentation.
    COMMIT_COOLDOWN_MS: float = 900.0

    # -- inputs ------------------------------------------------------------

    def on_vad(self, result: VADResult) -> None:
        """Feed a VAD verdict."""
        now = time.monotonic()
        self._last_audio_at = now
        self._vad_speech = result.is_speech

        # The VAD's accumulator only resets on a new onset, so a delta counts
        # exactly the silent frames since the last one.
        delta = max(0.0, result.silence_duration_ms - self._last_vad_silence_ms)
        self._last_vad_silence_ms = result.silence_duration_ms
        self._audio_silence_ms = 0.0 if result.is_speech else self._audio_silence_ms + delta

        self._vad_hangover = result.state_after is VADState.STOPPING
        self._voice_now = result.state_after is VADState.SPEAKING
        if self._voice_now:
            self._last_voiced_at = now

        # The caller started talking again, so the provider's end-of-utterance
        # is about a turn that is no longer over. It is only cleared on commit
        # otherwise, and the disagreement branch below counts from
        # `_endpoint_pending_since` regardless of what the caller is doing - so
        # left standing it commits mid-word. The longer the hangover, the wider
        # that window: at 300ms it was ~100ms, at 800ms it spans an ordinary
        # pause-and-continue.
        if (
            self._provider_endpoint
            and result.state_after is VADState.SPEAKING
            and result.consecutive_speech >= 2
        ):
            self._provider_endpoint = False
            self._endpoint_pending_since = None

        if result.speech_started:
            if self.state in (TurnState.IDLE, TurnState.COMMITTED):
                self._begin_turn(now)
            self.state = TurnState.USER_SPEAKING
            self._last_speech_at = now
            self._audio_silence_ms = 0.0
        elif result.is_speech:
            self.state = TurnState.USER_SPEAKING
            self._last_speech_at = now
        elif result.speech_ended and self.state == TurnState.USER_SPEAKING:
            self.state = TurnState.AWAITING_ENDPOINT
            # Both clocks restart here so they measure the same span: silence
            # since we began waiting, not since the VAD last heard a syllable.
            self._last_speech_at = now
            self._audio_silence_ms = 0.0

    def on_transcript(self, transcript: Transcript) -> None:
        """Feed an STT result."""
        if transcript.is_empty:
            # A bare end-of-utterance marker carries no words but is still the
            # fastest signal that the caller stopped (Deepgram's UtteranceEnd).
            # Dropping it would leave the turn waiting on our slower timer.
            if transcript.endpoint and self.current_text:
                self._provider_endpoint = True
                self._endpoint_pending_since = time.monotonic()
            return

        if transcript.language:
            self._language = transcript.language

        if self.state in (TurnState.IDLE, TurnState.COMMITTED):
            # Text can arrive before VAD confirms onset (provider-side VAD is
            # sometimes faster); treat it as the start of a turn.
            self._begin_turn(time.monotonic())
            self.state = TurnState.USER_SPEAKING

        words_before = len(self.current_text.split())
        if transcript.is_final:
            self._final_segments.append(transcript.text.strip())
            voiced_at = None if self._voice_now else self._last_voiced_at
            self._stt_lag_ms = (
                (time.monotonic() - voiced_at) * 1000 if voiced_at is not None else None
            )
            self._interim = ""
            if transcript.endpoint:
                self._provider_endpoint = True
                self._endpoint_pending_since = time.monotonic()
        else:
            self._interim = transcript.text.strip()
            self._streams_interims = True
        if len(self.current_text.split()) > words_before:
            self._last_word_at = time.monotonic()
            if not words_before:
                self._first_word_at = self._last_word_at

    def on_stt_stream(self) -> None:
        """Transcription moved to a new stream, perhaps of another provider."""
        self._streams_interims = False

    def _begin_turn(self, now: float) -> None:
        self._final_segments.clear()
        self._interim = ""
        self._language = None
        self._provider_endpoint = False
        self._endpoint_pending_since = None
        self._turn_started_at = now
        self._last_speech_at = now
        self._audio_silence_ms = 0.0

    # -- decision ----------------------------------------------------------

    def evaluate(self) -> TurnDecision:
        """Decide whether to close the turn. Call once per audio frame.

        The decision is driven by the live VAD verdict rather than the state
        label, because the two can legitimately disagree and an earlier version
        of this method deadlocked when they did. Two real cases:

        * A quiet caller, or upstream noise suppression, leaves speech below our
          energy threshold - STT transcribes it and reports an endpoint, but our
          VAD never saw a speech onset. Gating on ``AWAITING_ENDPOINT`` meant the
          turn never committed and the agent went silent for the rest of the
          call.
        * Constant background noise keeps VAD latched on, so ``speech_ended``
          never fires even though the caller stopped talking.

        Both are handled by trusting the provider's endpoint once VAD agrees, or
        once a short grace period has passed without agreement.
        """
        if self.state in (TurnState.IDLE, TurnState.COMMITTED):
            return TurnDecision()

        now = time.monotonic()
        text = self.current_text
        duration_ms = (now - self._turn_started_at) * 1000
        # Whichever clock has seen more silence. They agree on a live call;
        # taking the larger means neither a stalled transport nor a burst of
        # buffered audio can hold a finished turn open.
        silence_ms = max((now - self._last_speech_at) * 1000, self._audio_silence_ms)

        # Hard ceiling: someone is monologuing or the line is stuck open.
        if duration_ms >= self.config.max_turn_ms and text:
            return self._commit(text, "max_turn_duration", duration_ms)

        if not text:
            return TurnDecision()

        if self._vad_speech and self.is_backchannel is not None:
            limit_ms = (
                self.LONE_BACKCHANNEL_MS
                if self._streams_interims
                else self.LONE_BACKCHANNEL_FINALS_ONLY_MS
            )
            if (now - self._last_word_at) * 1000 >= limit_ms and self.is_backchannel(text):
                return self._commit(text, "lone_backchannel", duration_ms)

        # The provider reported end-of-utterance. It is faster than our own
        # timer and worth acting on - but it is *evidence*, not a verdict.
        #
        # Deepgram declares an utterance over after 300 ms of trailing silence,
        # which is endpointing tuned for transcription, not for conversation.
        # Measured across 130 turns of real calls it decided 72% of them, and
        # it splits sentences: "I had a problem while playing your" committed as
        # one turn and "treasure hunt." as the next, firing two LLM replies for
        # one thought. This branch used to commit outright, so `looks_complete`
        # - which would have held that turn open, "your" being a continuation
        # word - was never consulted on the majority of turns.
        #
        # So the endpoint now *shortens* the wait rather than removing it, and
        # the same completeness test governs both paths below.
        if self._provider_endpoint:
            floor_ms = self._endpoint_floor_ms(text)

            if not self._vad_speech:
                # The cooldown is a second, stricter guard against the same
                # fragmentation: Deepgram emits several finals for one
                # continuous sentence, each carrying an endpoint. A live call
                # went "What's on" -> "dental" -> "dental supports" in 1.7 s,
                # firing three LLM responses that each cancelled the previous
                # one mid-playback.
                if self._since_commit_ms(now) < self.COMMIT_COOLDOWN_MS:
                    floor_ms = max(floor_ms, self.config.silence_ms)
                if silence_ms < floor_ms:
                    return TurnDecision()
                return self._commit(text, "provider_endpoint", duration_ms)

            # VAD still hears speech while the provider says the turn is over.
            # Trusting the provider quickly is right when the caller has
            # genuinely finished and our energy threshold is simply latched on
            # noise - but not when the words themselves say more is coming.
            waited_ms = (
                (now - self._endpoint_pending_since) * 1000
                if self._endpoint_pending_since
                else 0.0
            )
            grace_ms = max(self.VAD_DISAGREEMENT_GRACE_MS, floor_ms)
            if waited_ms >= grace_ms:
                # Same decision either way; the label separates "our hangover
                # has not expired yet", which is routine once the hangover is
                # long, from "VAD genuinely still hears speech", which is the
                # deadlock this branch was written for. Collapsing them would
                # make the commit-reason mix - the only instrument we have for
                # judging endpointing - unreadable.
                reason = (
                    "provider_endpoint_hangover"
                    if self._vad_hangover
                    else "provider_endpoint_vad_disagree"
                )
                return self._commit(text, reason, duration_ms)
            return TurnDecision()

        # No provider endpoint: fall back to our own silence timer. A sentence
        # that reads finished gets the short window; one that trails off gets
        # the long one, because the caller is probably still thinking.
        if self._vad_speech:
            return TurnDecision()

        if ends_in_number(text):
            threshold, reason = self.config.number_silence_ms, "silence_number"
        elif looks_complete(text):
            threshold, reason = self.config.silence_ms, "silence_complete"
        else:
            threshold, reason = (
                self.config.incomplete_sentence_silence_ms,
                "silence_incomplete",
            )
        if silence_ms >= threshold:
            return self._commit(text, reason, duration_ms)

        return TurnDecision()

    def _endpoint_floor_ms(self, text: str) -> float:
        """Silence required before a provider endpoint may close the turn.

        The same completeness test the silence timer uses, applied to the
        provider path so the two agree. A finished-sounding sentence needs only
        a token pause, so "yes" and "next Tuesday" stay snappy; one that trails
        off gets the full incomplete-sentence window, because the provider
        calling it done is exactly the judgement we do not trust mid-thought.

        Digits are checked first and get their own window: a caller reading out
        a phone number pauses between groups, and STT punctuates those pauses.
        """
        if ends_in_number(text):
            return float(self.config.number_silence_ms)
        if looks_complete(text):
            return float(self.config.provider_endpoint_silence_ms)
        return float(self.config.incomplete_sentence_silence_ms)

    def _since_commit_ms(self, now: float) -> float:
        if not self._last_commit_at:
            return float("inf")
        return (now - self._last_commit_at) * 1000

    def _commit(self, text: str, reason: str, duration_ms: float) -> TurnDecision:
        self.state = TurnState.COMMITTED
        self._last_commit_at = time.monotonic()
        voiced_at, self._last_voiced_at = self._last_voiced_at, None
        decision = TurnDecision(
            should_commit=True,
            text=text,
            reason=reason,
            language=self._language,
            duration_ms=duration_ms,
            endpoint_ms=(self._last_commit_at - voiced_at) * 1000 if voiced_at is not None else 0.0,
            first_word_at=self._first_word_at,
            last_word_at=self._last_word_at,
            stt_lag_ms=self._stt_lag_ms,
        )
        self._stt_lag_ms = None
        self._final_segments.clear()
        self._interim = ""
        self._provider_endpoint = False
        return decision

    # -- introspection -----------------------------------------------------

    @property
    def current_text(self) -> str:
        """Everything heard this turn, finals plus the live interim."""
        parts = [*self._final_segments, self._interim]
        return " ".join(p for p in parts if p).strip()

    @property
    def last_word_at(self) -> float:
        """When the recogniser last sent something, on the monotonic clock."""
        return self._last_word_at

    @property
    def has_interim(self) -> bool:
        """Is the end of :attr:`current_text` still being recognised?"""
        return bool(self._interim)

    @property
    def has_pending_text(self) -> bool:
        return bool(self.current_text)

    def idle_ms(self) -> float:
        """Caller silence since the agent finished speaking - drives re-engagement.

        Measured from the later of the caller's last speech and the agent's
        last audible moment (see :meth:`mark_agent_active`).
        """
        since = max(self._last_speech_at, self._agent_active_at)
        return (time.monotonic() - since) * 1000

    def mark_agent_active(self, at: float | None = None) -> None:
        """Record that the agent was audible at ``at`` (default: now).

        Never moves the clock backwards, so callers can feed it a possibly
        stale timestamp (e.g. when playback last drained) without checks.
        """
        at = time.monotonic() if at is None else at
        if at > self._agent_active_at:
            self._agent_active_at = at

    def reset(self) -> None:
        self.state = TurnState.IDLE
        self._final_segments.clear()
        self._interim = ""
        self._language = None
        self._provider_endpoint = False
        self._last_speech_at = time.monotonic()
        self._audio_silence_ms = 0.0
        self._vad_hangover = False
        self._last_voiced_at = None
        self._stt_lag_ms = None


def looks_complete(text: str) -> bool:
    """Heuristic: does this transcript read like a finished thought?

    Used only to choose between a short and a long endpoint timer, so a wrong
    answer costs a few hundred milliseconds rather than a dropped turn.
    """
    stripped = text.strip()
    if not stripped:
        return False
    if stripped[-1] in _TERMINAL_PUNCTUATION:
        return True

    words = stripped.lower().replace(",", " ").split()
    if not words:
        return False
    # Ending on a conjunction or article almost always means more is coming.
    if words[-1].strip(".,;:") in _CONTINUATION_WORDS:
        return False
    # A bare acknowledgement stands on its own. Anything else without
    # punctuation is treated as unfinished - see _SHORT_COMPLETE_WORDS.
    return len(words) == 1 and words[0].strip(".,;:") in _SHORT_COMPLETE_WORDS


def ends_in_number(text: str) -> bool:
    """Does this transcript trail off on digits?

    A digit test rather than a word list because STT runs with
    ``smart_format`` (``core/providers/stt/deepgram.py``), which renders spoken
    numerals as digits: "four one five" arrives as "415". Checked before
    punctuation, matching Vapi's ``onNumberSeconds`` precedence - "my number is
    415 555." reads as a finished sentence and is not one.
    """
    words = text.strip().split()
    if not words:
        return False
    return any(c.isdigit() for c in words[-1])


# --------------------------------------------------------------------------- #
#  Barge-in
# --------------------------------------------------------------------------- #


#: Words, for comparing a transcript against the agent's own speech.
_WORD = re.compile(r"[^\W\d_]+", re.UNICODE)

#: Punctuation between or around words, hyphens included ("uh-huh").
_SEPARATORS = re.compile(r"[\s.,!?;:\"'“”‘’…।॥۔؟،。，！？、‐‑–—-]+")
_STRETCHED = re.compile(r"(.)\1{2,}")

#: Agreement this long is no longer a listening noise.
MAX_BACKCHANNEL_WORDS = 6


def _spoken_words(text: str) -> list[str]:
    """Words for comparison: one spelling per sound, whatever the STT wrote."""
    text = unicodedata.normalize("NFC", text.lower()).replace("\u200c", "").replace("\u200d", "")
    return [_STRETCHED.sub(r"\1\1", word) for word in _SEPARATORS.split(text) if word]


@dataclass
class BargeInDecision:
    should_interrupt: bool = False
    reason: str = ""


class BargeInGate:
    """Decides whether caller speech should stop the agent mid-sentence.

    Only consulted while the agent is speaking. The bar is deliberately higher
    than plain VAD: a cough, a door slam, or the caller saying "mm-hm" must not
    truncate the agent, but a genuine "wait, actually—" must stop it within a
    couple of hundred milliseconds.
    """

    #: Audio the caller must actually have heard before *anything* counts as an
    #: interruption.
    #:
    #: An interruption is a reaction, and there has to be something to react to.
    #: STT needs 200-400 ms to produce a first word, so a transcript that
    #: arrives while only a few tens of milliseconds have played describes
    #: speech the caller uttered *before the agent started* - the tail of their
    #: own last sentence, not a response to this one.
    #:
    #: Without this floor that tail cancelled the reply it had never heard. A
    #: live call interrupted at played_ms=40 - a twentieth of a second, less
    #: than one phoneme. The reply was discarded, the caller's continuing
    #: speech committed as a fresh turn carrying words that had already been
    #: answered, and the agent answered them again. It compounds: every
    #: discarded reply leaves the caller waiting, so they talk more, so the
    #: next reply is discarded too, and the agent runs a question behind for
    #: the rest of the call.
    #:
    #: 400 ms is roughly a short word - enough to be heard and reacted to,
    #: short enough that a real interruption still feels immediate.
    MIN_AUDIBLE_MS: float = 400.0
    #: About three seconds of speech.
    LATE_WORDS: int = 8

    def __init__(self, config: BargeInConfig) -> None:
        self.config = config
        self._backchannels = {tuple(_spoken_words(p)) for p in config.backchannel_phrases} - {()}
        self._triggered = False

    def evaluate(
        self,
        vad: VADResult,
        transcript_text: str = "",
        *,
        interim: bool = False,
        played_ms: float = 0.0,
        agent_text: str = "",
    ) -> BargeInDecision:
        """Decide whether to interrupt.

        ``played_ms`` is how much of the current agent utterance the caller has
        actually heard, and ``agent_text`` is what the agent is saying. Both
        exist to survive a line with no echo cancellation - see
        :attr:`BargeInConfig.echo_guard_ms`.
        """
        if not self.config.enabled or self._triggered:
            return BargeInDecision()

        if not vad.is_speech:
            return BargeInDecision()

        # Sustained speech is the primary gate - it filters transients that a
        # single-frame energy check would let through.
        if vad.speech_duration_ms < self.config.min_speech_ms:
            return BargeInDecision()

        # Nothing audible yet, so nothing to interrupt. See MIN_AUDIBLE_MS.
        # Applies to both paths below: `echo_guard_ms` already covers the
        # energy-only path at a longer window, but the transcript path had no
        # floor of its own and that is the one that fired at 40 ms.
        if played_ms < self.MIN_AUDIBLE_MS:
            return BargeInDecision()

        in_echo_window = played_ms < self.config.echo_guard_ms

        text = transcript_text.strip()
        if text:
            if self.is_backchannel(text, interim=interim):
                return BargeInDecision()
            if self.config.min_words and len(text.split()) < self.config.min_words:
                return BargeInDecision()
            # Echo does not just trip the VAD, it also transcribes - as the
            # agent's own words. Treating that as an interruption makes the
            # agent cut itself off and then answer itself.
            if self.is_echo(text, agent_text):
                return BargeInDecision()
            self._triggered = True
            return BargeInDecision(should_interrupt=True, reason="speech_with_transcript")

        # No transcript. On a line without echo cancellation this is almost
        # always the agent hearing itself, so by default we wait for words.
        if self.config.require_transcript or in_echo_window:
            return BargeInDecision()

        # Comfortably clear of the threshold in force, rather than a constant.
        # This used to read `vad.snr >= 2.5`, which is 1.25x the energy
        # detector's continue_ratio of 2.0 - identical arithmetic, but written
        # so it survives a detector whose numbers are probabilities rather than
        # ratios. Hardcoding 2.5 against a neural VAD would silently disable
        # this path, since no probability ever reaches it.
        if vad.snr >= vad.active_ratio * 1.25:
            self._triggered = True
            return BargeInDecision(should_interrupt=True, reason="sustained_speech")

        return BargeInDecision()

    @staticmethod
    def is_echo(heard: str, agent_text: str, *, overlap: float = 0.6) -> bool:
        """True when the transcript looks like the agent's own audio coming back.

        Compares word sets rather than substrings: echo is degraded by the
        codec, so STT returns an approximation of what the agent said, not a
        clean copy. A caller genuinely interrupting says something different -
        and if they happen to repeat the agent's words back, the worst outcome
        is one missed interruption rather than a call where the agent talks
        over itself.
        """
        if not agent_text:
            return False
        heard_words = {w for w in _WORD.findall(heard.lower()) if len(w) > 2}
        if not heard_words:
            return False
        agent_words = {w for w in _WORD.findall(agent_text.lower()) if len(w) > 2}
        if not agent_words:
            return False
        return len(heard_words & agent_words) / len(heard_words) >= overlap

    @staticmethod
    def is_late_echo(heard: str, spoken: str) -> bool:
        """The same once ``spoken`` has been played to its end.

        Only its last words can still be coming back: as many as were heard, and
        :attr:`LATE_WORDS` more for the time recognition takes. Somebody who
        repeats what was said before that is answering.
        """
        last = len(_WORD.findall(heard)) + BargeInGate.LATE_WORDS
        return BargeInGate.is_echo(heard, " ".join(_WORD.findall(spoken)[-last:]))

    def is_backchannel(self, text: str, *, interim: bool = False) -> bool:
        """Is ``text`` nothing but listening noises ("mm-hm", "accha theek hai")?

        With ``interim``, more words may follow, so a last phrase that is only
        begun ("theek" of "theek hai") counts too. If the next word makes it
        something else, that is an interruption then.
        """
        words = tuple(_spoken_words(text))
        if not words or len(words) > MAX_BACKCHANNEL_WORDS:
            return False
        #: Positions up to which the words split into whole phrases.
        reachable = {0}
        for end in range(1, len(words) + 1):
            if any(words[start:end] in self._backchannels for start in reachable):
                reachable.add(end)
        if len(words) in reachable:
            return True
        return interim and any(
            phrase[: len(words) - start] == words[start:]
            for start in reachable
            for phrase in self._backchannels
        )

    def arm(self) -> None:
        """Re-arm for a new agent utterance."""
        self._triggered = False
