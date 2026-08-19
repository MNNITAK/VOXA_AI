"""Neural voice activity detection, via Silero's ONNX model.

The energy detector in :mod:`core.engine.vad` decides "is this frame louder
than the room?". That is a proxy for speech, and on a real line it is a poor
one: it fires on a door slam, misses a quiet caller, and its raw per-frame
verdict flaps on and off *inside* a word - measured on clean studio speech it
produced 277 speech frames out of 575 where the words covered nearly all of
them, and only the hangover papered over the gaps. Silero answers the actual
question, "does this sound like a human talking?", and answers it smoothly:
0.006 on silence against 0.73 on speech in the same recording.

Three things make it usable in an audio callback rather than an experiment:

* **No torch.** The PyPI ``silero-vad`` package pulls torch and torchaudio -
  roughly 2 GB to run a 2.2 MB model. This talks to the ONNX graph directly,
  so the only dependency is ``onnxruntime``.
* **It is cheap.** 0.275 ms per inference at the median, 1.1 ms at the worst,
  against a 20 ms frame budget - and inference runs on five of every eight
  frames, not all of them. Single-threaded on purpose: the worker's
  parallelism is calls, and letting each detector spawn a thread pool would
  contend for the same cores fifty times a second per call.
* **It degrades rather than fails.** If ``onnxruntime`` is missing or the
  model will not load, :func:`load` returns ``None`` and the caller keeps the
  energy detector. A voice platform that cannot start because its VAD has no
  wheel is worse than one running a simpler detector.

The output deliberately wears the same shape as :class:`~core.engine.vad.VADResult`,
including onset counting and hangover, so the turn detector, the barge-in gate
and the whole VAD debugger work unchanged. Where a field has no neural analogue
it is documented below rather than quietly faked.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from core.engine.audio import rms
from core.engine.vad import VADResult, VADState

logger = logging.getLogger(__name__)

#: Bumped when the model, the sample window or the sensitivity mapping
#: changes. Recorded on every trace, for the same reason the energy detector
#: records its own: a threshold comparison means nothing without knowing which
#: thresholds applied.
SILERO_ALGORITHM = "silero-onnx"
SILERO_CONFIG_VERSION = 1

#: The model is vendored rather than downloaded. A build that reaches out to
#: the network for a 2.2 MB file is a build that fails in a locked-down CI
#: runner, in an air-gapped deployment, and on the morning GitHub is down.
MODEL_PATH = Path(__file__).parent / "models" / "silero_vad.onnx"

#: Silero v5 consumes exactly 512 samples at 16 kHz - 32 ms. Our frames are
#: 20 ms, so the detector buffers and runs inference on its own cadence.
WINDOW_SAMPLES = 512

#: ...preceded by 64 samples of the previous window. This is not optional and
#: it is not in the ONNX signature, which declares ``input`` as ``[None,
#: None]`` and so accepts a bare 512 without complaint - and then returns
#: ~0.001 on speech. Feeding it 576 is the difference between a working
#: detector and one that reports silence through an entire call.
CONTEXT_SAMPLES = 64

#: Recurrent state carried between windows, shaped [2, batch, 128].
STATE_SHAPE = (2, 1, 128)

SAMPLE_RATE = 16_000


def load(sensitivity: float, **kwargs: Any) -> "SileroVAD | None":
    """Build a detector from the sensitivity slider, or ``None`` if unavailable.

    Every failure here is survivable - a missing wheel, a corrupt model, an
    unsupported platform - and none of them should stop a call connecting. The
    log line is deliberately at warning level: running the fallback detector is
    a fact worth knowing when a trace looks wrong three weeks later.
    """
    try:
        return SileroVAD.from_sensitivity(sensitivity, **kwargs)
    except Exception as exc:  # noqa: BLE001 - any failure means "no neural VAD"
        logger.warning(
            "Silero VAD unavailable (%s: %s) - falling back to the energy detector. "
            "Install onnxruntime to enable it.",
            type(exc).__name__,
            exc,
        )
        return None


class SileroVAD:
    """Silero v5 speech probability, wrapped in the engine's VAD contract.

    The onset and hangover machinery is intentionally identical to
    :class:`~core.engine.vad.EnergyVAD`. Only the per-frame verdict changes:
    "energy cleared an adaptive floor" becomes "the model says this is speech".
    Everything downstream - turn detection, barge-in, the trace format, the
    debugger's panels - keeps working because the shape did not move.
    """

    def __init__(
        self,
        *,
        sample_rate: int = SAMPLE_RATE,
        frame_ms: float = 20.0,
        #: Probability required to *enter* speech.
        start_threshold: float = 0.5,
        #: Lower probability required to *stay* in speech (hysteresis). Silero's
        #: own VADIterator uses threshold - 0.15; kept, because it is tuned
        #: against the model rather than guessed.
        continue_threshold: float = 0.35,
        #: Absolute level below which nothing counts, whatever the model says.
        #: A cheap guard against a digitally silent line: it costs one RMS per
        #: frame, which we compute anyway for the trace.
        min_energy: float = 0.0005,
        #: Consecutive speech frames needed to confirm onset.
        onset_frames: int = 2,
        #: Silence tolerated inside one speech run before it is closed. Matches
        #: the energy detector's default for the same reason - it is sized to a
        #: mid-sentence breath, not to the detector.
        hangover_ms: float = 800.0,
        model_path: Path | str = MODEL_PATH,
        #: The slider this instance came from, when it came from one. Recorded
        #: for traces only; nothing reads it to make a decision.
        sensitivity: float = -1.0,
    ) -> None:
        if sample_rate != SAMPLE_RATE:
            raise ValueError(
                f"Silero v5 runs at {SAMPLE_RATE} Hz; got {sample_rate}. "
                "Resample upstream rather than reconfiguring the model."
            )

        # Imported here, not at module scope: `core` must import cleanly
        # without onnxruntime present, so that `load()` can report the absence
        # instead of the process dying at import time.
        import numpy as np
        import onnxruntime as ort

        self._np = np

        path = Path(model_path)
        if not path.is_file():
            raise FileNotFoundError(f"Silero model missing at {path}")

        options = ort.SessionOptions()
        # One call is one conversation; parallelism belongs to the worker.
        options.inter_op_num_threads = 1
        options.intra_op_num_threads = 1
        options.log_severity_level = 3
        self._session = ort.InferenceSession(
            str(path), sess_options=options, providers=["CPUExecutionProvider"]
        )

        self.sensitivity = sensitivity
        self.sample_rate = sample_rate
        self.frame_ms = frame_ms
        self.start_threshold = start_threshold
        self.continue_threshold = continue_threshold
        self.min_energy = min_energy
        self.onset_frames = onset_frames
        self.hangover_frames = max(1, int(hangover_ms / frame_ms))
        self.model_path = str(path)

        self._sr = np.array(sample_rate, dtype=np.int64)
        self._pending = np.zeros(0, dtype=np.float32)
        self._context = np.zeros(CONTEXT_SAMPLES, dtype=np.float32)
        self._state = np.zeros(STATE_SHAPE, dtype=np.float32)
        self._prob = 0.0

        self._in_speech = False
        self._consecutive_speech = 0
        self._consecutive_silence = 0
        self._speech_ms = 0.0
        self._silence_ms = 0.0

    # -- tuning ------------------------------------------------------------

    @classmethod
    def from_sensitivity(
        cls,
        sensitivity: float,
        *,
        sample_rate: int = SAMPLE_RATE,
        frame_ms: float = 20.0,
        **kwargs: Any,
    ) -> "SileroVAD":
        """Build from the dashboard's single 0..1 sensitivity slider.

        The usable range is much narrower than the energy detector's, because
        the model is not guessing. Silence sits near 0.006 and speech near
        0.73, so anything between roughly 0.2 and 0.7 separates them cleanly;
        the slider moves within that band rather than across the whole 0..1
        interval, where it would only ever produce a detector that hears
        everything or nothing.
        """
        sensitivity = max(0.0, min(1.0, sensitivity))
        start = 0.7 - 0.4 * sensitivity  # 0.7 at 0, 0.5 at 0.5, 0.3 at 1
        return cls(
            sensitivity=sensitivity,
            sample_rate=sample_rate,
            frame_ms=frame_ms,
            start_threshold=start,
            continue_threshold=max(0.1, start - 0.15),
            onset_frames=3 - int(2 * sensitivity),
            hangover_ms=1000 - 400 * sensitivity,
            **kwargs,
        )

    # -- detection ---------------------------------------------------------

    def process(self, frame: bytes) -> VADResult:
        """One 20 ms frame in, one verdict out.

        Inference happens on 512-sample boundaries, which do not line up with
        20 ms frames - 320 samples each. Rather than change the engine's frame
        size to suit the model, the detector buffers and carries the last
        probability forward across the frames between inferences. Callers get
        one verdict per frame either way, so the trace cadence, the hangover
        counters and the turn detector all stay on a 20 ms grid.
        """
        state_before = self._state_of()

        energy = rms(frame)
        self._buffer(frame)
        while len(self._pending) >= WINDOW_SAMPLES:
            window = self._pending[:WINDOW_SAMPLES]
            self._pending = self._pending[WINDOW_SAMPLES:]
            self._prob = self._infer(window)

        threshold = self.continue_threshold if self._in_speech else self.start_threshold
        energy_pass = energy >= self.min_energy
        prob_pass = self._prob >= threshold
        frame_is_speech = energy_pass and prob_pass

        started = False
        ended = False

        if frame_is_speech:
            self._consecutive_speech += 1
            self._consecutive_silence = 0
            if not self._in_speech and self._consecutive_speech >= self.onset_frames:
                self._in_speech = True
                started = True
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
                    self._speech_ms += self.frame_ms

        return VADResult(
            is_speech=self._in_speech,
            energy=energy,
            # No analogue. The model has no notion of an ambient level, and
            # inventing one would put a made-up line on the debugger's floor
            # panel. Zero reads as "not measured" there.
            noise_floor=0.0,
            # Carries the speech probability. `snr` is the column the trace and
            # the debugger already use for "the number that was compared
            # against active_ratio", and prob-vs-threshold is exactly that
            # comparison. `config_snapshot()["algorithm"]` is what tells a
            # reader which units they are looking at.
            snr=self._prob,
            speech_started=started,
            speech_ended=ended,
            speech_duration_ms=self._speech_ms,
            silence_duration_ms=self._silence_ms,
            energy_pass=energy_pass,
            snr_pass=prob_pass,
            speech_candidate=frame_is_speech,
            active_ratio=threshold,
            consecutive_speech=self._consecutive_speech,
            consecutive_silence=self._consecutive_silence,
            state_before=state_before,
            state_after=self._state_of(),
        )

    def _buffer(self, frame: bytes) -> None:
        """Append one frame of s16le PCM to the pending window."""
        np = self._np
        samples = np.frombuffer(frame, dtype=np.int16).astype(np.float32) / 32768.0
        self._pending = np.concatenate([self._pending, samples])

    def _infer(self, window: Any) -> float:
        np = self._np
        # 64 samples of the previous window, then this one. See CONTEXT_SAMPLES.
        payload = np.concatenate([self._context, window]).reshape(1, -1)
        output, self._state = self._session.run(
            None, {"input": payload, "state": self._state, "sr": self._sr}
        )
        self._context = window[-CONTEXT_SAMPLES:]
        return float(output[0][0])

    def _state_of(self) -> VADState:
        if self._in_speech:
            return VADState.STOPPING if self._consecutive_silence else VADState.SPEAKING
        return VADState.STARTING if self._consecutive_speech else VADState.QUIET

    def config_snapshot(self) -> dict[str, float | int | str]:
        """Exactly the parameters this instance is deciding with.

        Same keys as the energy detector wherever they mean the same thing, so
        the debugger needs no special case: ``start_ratio`` and
        ``continue_ratio`` carry the probability thresholds, and ``algorithm``
        says what the units are.
        """
        return {
            "algorithm": SILERO_ALGORITHM,
            "config_version": SILERO_CONFIG_VERSION,
            "sample_rate": self.sample_rate,
            "frame_ms": self.frame_ms,
            "start_ratio": self.start_threshold,
            "continue_ratio": self.continue_threshold,
            "min_energy": self.min_energy,
            "onset_frames": self.onset_frames,
            "hangover_frames": self.hangover_frames,
            "hangover_ms": self.hangover_frames * self.frame_ms,
            "window_samples": WINDOW_SAMPLES,
            "context_samples": CONTEXT_SAMPLES,
            "model": self.model_path,
            "sensitivity": self.sensitivity,
        }

    def reset(self) -> None:
        np = self._np
        self._pending = np.zeros(0, dtype=np.float32)
        self._context = np.zeros(CONTEXT_SAMPLES, dtype=np.float32)
        self._state = np.zeros(STATE_SHAPE, dtype=np.float32)
        self._prob = 0.0
        self._in_speech = False
        self._consecutive_speech = 0
        self._consecutive_silence = 0
        self._speech_ms = 0.0
        self._silence_ms = 0.0

    @property
    def is_speaking(self) -> bool:
        return self._in_speech
