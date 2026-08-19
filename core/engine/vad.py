"""Voice activity detection.

Detecting *when the caller is speaking* is the single most important signal in
the engine: it drives turn-taking, barge-in and silence timeouts. Get it wrong
and the agent either talks over people or sits in silence.

:class:`EnergyVAD` is the built-in detector. It is deliberately dependency-free
- neural VADs (Silero, WebRTC) ship as native wheels that lag new Python
releases, and a voice platform that cannot start because its VAD has no wheel is
worse than one using a simpler detector. The implementation compensates with an
**adaptive noise floor**: rather than a fixed threshold (which fails on any real
phone line, where background level varies by 30 dB between a quiet office and a
car), it continuously tracks the ambient level and treats speech as energy that
rises meaningfully above it.

Anything implementing :class:`VADProtocol` can be substituted, and one thing
does: :mod:`core.engine.silero` wraps Silero's ONNX model and is what a session
uses when ``onnxruntime`` is present. This detector is the fallback for when it
is not.
"""

from __future__ import annotations

import logging
from collections import deque
from dataclasses import dataclass
from typing import Protocol

from core.config.enums import StrEnum
from core.engine.audio import rms

logger = logging.getLogger(__name__)

#: Bumped when the algorithm or the sensitivity mapping changes. Recorded on
#: every trace so a call debugged next quarter can be read against the rules
#: that were actually in force when it happened - a threshold comparison is
#: meaningless without knowing which thresholds applied.
VAD_ALGORITHM = "energy-adaptive-floor"
VAD_CONFIG_VERSION = 2


class VADState(StrEnum):
    """The detector's position in the onset/hangover cycle.

    Derived from ``_in_speech`` and the two run counters rather than stored:
    the detector has always had these four states, it just never named them.
    Naming them costs nothing at runtime and is what makes a state timeline
    possible in the debugger.
    """

    #: Not in speech, and no candidate frames accumulated.
    QUIET = "quiet"
    #: Not in speech, but candidate frames are accumulating toward onset.
    STARTING = "starting"
    #: In speech, and the current frame is still a candidate.
    SPEAKING = "speaking"
    #: In speech, but silence is accumulating toward the hangover limit.
    STOPPING = "stopping"


@dataclass
class VADResult:
    """Per-frame verdict.

    The fields below ``silence_duration_ms`` are **diagnostics**. Every one of
    them is a value ``process()`` already computed in order to reach its
    decision; they are surfaced rather than recalculated, so what the debugger
    displays is by construction what the detector actually used. They have
    defaults and no consumer is required to read them.
    """

    is_speech: bool
    #: Normalised RMS of this frame, 0..1.
    energy: float
    #: Current ambient level estimate, 0..1.
    noise_floor: float
    #: How far above the floor this frame sits (linear ratio).
    snr: float
    #: Rising edge: speech just began.
    speech_started: bool = False
    #: Falling edge: speech just ended (after the hangover window).
    speech_ended: bool = False
    #: Continuous speech duration so far, in milliseconds.
    speech_duration_ms: float = 0.0
    #: Continuous silence duration so far, in milliseconds.
    silence_duration_ms: float = 0.0

    # -- diagnostics -------------------------------------------------------
    #: ``energy >= min_energy`` - the absolute-level half of the test.
    energy_pass: bool = True
    #: ``snr >= active_ratio`` - the above-the-floor half of the test.
    snr_pass: bool = True
    #: Both halves together: this frame looked like speech *before* onset and
    #: hangover were applied. The difference between this and ``is_speech`` is
    #: precisely what onset/hangover contributed.
    speech_candidate: bool = False
    #: Which ratio the test actually used this frame. Equals ``start_ratio``
    #: when entering and ``continue_ratio`` when already in speech - reading it
    #: back is the only way to see hysteresis working.
    active_ratio: float = 0.0
    #: Speech run length in frames, after this frame.
    consecutive_speech: int = 0
    #: Silence run length in frames, after this frame.
    consecutive_silence: int = 0
    #: State before and after this frame.
    state_before: VADState = VADState.QUIET
    state_after: VADState = VADState.QUIET


class VADProtocol(Protocol):
    """What the engine requires of a detector.

    ``config_snapshot`` is part of the contract, not an extra: the session
    records it on every trace, so a detector without one crashes at
    construction rather than at some later interesting moment.
    """

    def process(self, frame: bytes) -> VADResult: ...
    def reset(self) -> None: ...
    def config_snapshot(self) -> dict[str, float | int | str]: ...


class EnergyVAD:
    """Adaptive energy-threshold voice activity detector.

    Three mechanisms make this usable on real calls:

    1. **Adaptive floor.** The ambient level is estimated from the quietest
       recent frames, so the detector calibrates itself to the line within about
       a second instead of relying on a threshold tuned for one environment.
    2. **Hysteresis.** Entering speech requires a higher ratio than staying in
       it, which stops the detector flapping on the natural amplitude dips
       inside a word.
    3. **Hangover.** Speech is not declared over until silence persists, so
       normal inter-word pauses do not end a turn prematurely.
    """

    def __init__(
        self,
        *,
        sample_rate: int = 16_000,
        frame_ms: float = 20.0,
        #: Ratio above the noise floor required to *enter* speech.
        start_ratio: float = 3.0,
        #: Lower ratio required to *stay* in speech (hysteresis).
        continue_ratio: float = 1.8,
        #: Absolute level below which nothing counts as speech, whatever the
        #: floor. Guards against a near-silent line producing huge ratios.
        min_energy: float = 0.006,
        #: Consecutive speech frames needed to confirm onset.
        onset_frames: int = 2,
        #: Silence tolerated inside one speech run before it is closed. Long
        #: enough to sit through an ordinary mid-sentence breath - see
        #: :meth:`from_sensitivity`, which is where production values come from.
        hangover_ms: float = 800.0,
        #: Window used to estimate the ambient level.
        noise_window_ms: float = 1_500.0,
        #: The slider this instance was derived from, when it was. Recorded for
        #: traces only - nothing reads it to make a decision.
        sensitivity: float = -1.0,
    ) -> None:
        self.sensitivity = sensitivity
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms
        self.start_ratio = start_ratio
        self.continue_ratio = continue_ratio
        self.min_energy = min_energy
        self.onset_frames = onset_frames
        self.hangover_frames = max(1, int(hangover_ms / frame_ms))

        window = max(8, int(noise_window_ms / frame_ms))
        self._recent: deque[float] = deque(maxlen=window)
        self._noise_floor = min_energy
        self._in_speech = False
        self._consecutive_speech = 0
        self._consecutive_silence = 0
        self._speech_ms = 0.0
        self._silence_ms = 0.0

    # -- tuning ------------------------------------------------------------

    @classmethod
    def from_sensitivity(
        cls, sensitivity: float, *, sample_rate: int = 16_000, frame_ms: float = 20.0
    ) -> "EnergyVAD":
        """Build from the dashboard's single 0..1 sensitivity slider.

        High sensitivity means the agent yields easily (good for conversational
        agents); low means it holds the floor through background noise (good for
        outbound calls into noisy environments).
        """
        sensitivity = max(0.0, min(1.0, sensitivity))
        return cls(
            sensitivity=sensitivity,
            sample_rate=sample_rate,
            frame_ms=frame_ms,
            # 5.0x at sensitivity 0 down to 1.8x at sensitivity 1.
            start_ratio=5.0 - 3.2 * sensitivity,
            continue_ratio=2.6 - 1.2 * sensitivity,
            min_energy=0.012 - 0.008 * sensitivity,
            onset_frames=3 - int(2 * sensitivity),
            # 1000ms at sensitivity 0 down to 600ms at sensitivity 1.
            #
            # Was 400-200ms. That is shorter than an ordinary mid-sentence
            # breath, so the detector closed speech runs while the caller was
            # still mid-thought and handed the turn detector a boundary that
            # was not one. Vapi has no directly comparable knob - its nearest
            # equivalents are transcript-side (onNoPunctuationSeconds 1.5s) -
            # but LiveKit's Silero default (min_silence_duration 0.55s) sits in
            # the same range, and 800ms at the default sensitivity is the
            # deliberate choice made here.
            #
            # This is additive latency on turns that reach the silence timer:
            # `TurnDetector.on_vad` restarts its clocks at `speech_ended`, so
            # the endpoint floor only begins counting once the hangover is
            # spent. See the table in the endpointing tests.
            hangover_ms=1000 - 400 * sensitivity,
        )

    # -- detection ---------------------------------------------------------

    def process(self, frame: bytes) -> VADResult:
        state_before = self._state()

        energy = rms(frame)
        self._recent.append(energy)
        self._update_noise_floor()

        floor = max(self._noise_floor, 1e-6)
        snr = energy / floor
        ratio = self.continue_ratio if self._in_speech else self.start_ratio
        # Split rather than short-circuited, so the debugger can say which half
        # failed. `and` on the next line is the identical test the detector has
        # always made - evaluating both halves eagerly changes nothing but
        # costs one float comparison that would otherwise be skipped.
        energy_pass = energy >= self.min_energy
        snr_pass = snr >= ratio
        frame_is_speech = energy_pass and snr_pass

        started = False
        ended = False

        if frame_is_speech:
            self._consecutive_speech += 1
            self._consecutive_silence = 0
            if not self._in_speech and self._consecutive_speech >= self.onset_frames:
                self._in_speech = True
                started = True
                # Credit the frames that established the onset so short
                # utterances are not under-measured.
                self._speech_ms = self._consecutive_speech * self.frame_ms
                self._silence_ms = 0.0
            elif self._in_speech:
                self._speech_ms += self.frame_ms
        else:
            self._consecutive_speech = 0
            self._consecutive_silence += 1
            self._silence_ms += self.frame_ms
            if self._in_speech:
                if self._consecutive_silence >= self.hangover_frames:
                    self._in_speech = False
                    ended = True
                    self._speech_ms = 0.0
                else:
                    # Inside the hangover window - still speech.
                    self._speech_ms += self.frame_ms

        return VADResult(
            is_speech=self._in_speech,
            energy=energy,
            noise_floor=self._noise_floor,
            snr=snr,
            speech_started=started,
            speech_ended=ended,
            speech_duration_ms=self._speech_ms,
            silence_duration_ms=self._silence_ms,
            energy_pass=energy_pass,
            snr_pass=snr_pass,
            speech_candidate=frame_is_speech,
            active_ratio=ratio,
            consecutive_speech=self._consecutive_speech,
            consecutive_silence=self._consecutive_silence,
            state_before=state_before,
            state_after=self._state(),
        )

    def _state(self) -> VADState:
        """The four-state view of the detector, derived not stored."""
        if self._in_speech:
            return VADState.STOPPING if self._consecutive_silence else VADState.SPEAKING
        return VADState.STARTING if self._consecutive_speech else VADState.QUIET

    def config_snapshot(self) -> dict[str, float | int | str]:
        """Exactly the parameters this instance is deciding with.

        Read off the live object rather than recomputed from sensitivity, so a
        trace records what ran even if the mapping in
        :meth:`from_sensitivity` is changed later.
        """
        return {
            "algorithm": VAD_ALGORITHM,
            "config_version": VAD_CONFIG_VERSION,
            "sample_rate": self.sample_rate,
            "frame_ms": self.frame_ms,
            "start_ratio": self.start_ratio,
            "continue_ratio": self.continue_ratio,
            "min_energy": self.min_energy,
            "onset_frames": self.onset_frames,
            "hangover_frames": self.hangover_frames,
            "hangover_ms": self.hangover_frames * self.frame_ms,
            "noise_window_frames": self._recent.maxlen or 0,
            "noise_percentile": 0.2,
            "noise_alpha_down": 0.3,
            "noise_alpha_up": 0.05,
            "sensitivity": self.sensitivity,
        }

    def _update_noise_floor(self) -> None:
        """Estimate ambient level from the quieter part of the recent window.

        Using a low percentile rather than a mean keeps speech itself from
        inflating the floor - otherwise a talkative caller would gradually raise
        the threshold until the detector stopped hearing them.
        """
        if len(self._recent) < 8:
            return
        ordered = sorted(self._recent)
        index = max(0, int(len(ordered) * 0.2) - 1)
        observed = ordered[index]
        # Track downward fast (the line got quieter) and upward slowly (avoid
        # chasing a burst of noise).
        alpha = 0.3 if observed < self._noise_floor else 0.05
        self._noise_floor = (1 - alpha) * self._noise_floor + alpha * observed
        self._noise_floor = max(self._noise_floor, 1e-5)

    def reset(self) -> None:
        self._recent.clear()
        self._noise_floor = self.min_energy
        self._in_speech = False
        self._consecutive_speech = 0
        self._consecutive_silence = 0
        self._speech_ms = 0.0
        self._silence_ms = 0.0

    @property
    def is_speaking(self) -> bool:
        return self._in_speech
