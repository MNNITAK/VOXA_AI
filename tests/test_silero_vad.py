"""Silero VAD: does it detect speech, and does it cost what we think.

Every test here runs against a real recording rather than a synthetic signal.
That is not fastidiousness - a hand-built harmonic stack with formants and a
syllable envelope, which sounds voice-like by every measure an energy detector
uses, scores **0.001** on Silero. A suite built from tones would have passed
while the detector reported silence through every live call. It did, during
development, until the missing 64-sample context was found.
"""

from __future__ import annotations

import statistics
import time
from pathlib import Path

import pytest

from core.engine.vad import VADState

silero = pytest.importorskip("core.engine.silero")
pytest.importorskip("onnxruntime")

FIXTURE = Path(__file__).parent / "fixtures" / "speech_16k_mono.pcm"
FRAME_BYTES = int(16_000 * 0.02) * 2  # 20ms of s16le mono
QUIET_FRAME = b"\x00\x00" * 320


def frames(pcm: bytes) -> list[bytes]:
    return [pcm[i : i + FRAME_BYTES] for i in range(0, len(pcm) - FRAME_BYTES, FRAME_BYTES)]


@pytest.fixture(scope="module")
def speech() -> list[bytes]:
    return frames(FIXTURE.read_bytes())


@pytest.fixture
def vad():
    detector = silero.load(sensitivity=0.5, sample_rate=16_000, frame_ms=20.0)
    assert detector is not None, "onnxruntime is installed, so this must load"
    return detector


# --------------------------------------------------------------------------- #
#  Does it work
# --------------------------------------------------------------------------- #


def test_it_separates_speech_from_silence(vad, speech) -> None:
    """The whole reason for the swap, stated as a number.

    ``snr`` carries the speech probability for this detector - see the field
    comment in ``silero.py``.
    """
    quiet = [vad.process(QUIET_FRAME).snr for _ in range(50)]
    vad.reset()
    spoken = [vad.process(f).snr for f in speech]

    assert max(quiet) < 0.1, f"silence scored {max(quiet):.3f}"
    assert statistics.mean(spoken) > 0.5, f"speech averaged {statistics.mean(spoken):.3f}"
    # A wide margin is the point: the energy detector's equivalent gap moves
    # with the room, and this one does not.
    assert statistics.mean(spoken) > max(quiet) * 10


def test_speech_is_found_as_a_run_not_a_flicker(vad, speech) -> None:
    """Raw per-frame verdicts must be steady enough to stand on their own.

    The energy detector's raw candidates flap on and off inside a word - on
    this same recording it marked 277 of 575 frames as candidates while the
    speaker was talking almost throughout, and only the hangover hid it. A
    neural verdict that needed the same rescue would be no improvement.
    """
    for _ in range(25):
        vad.process(QUIET_FRAME)
    results = [vad.process(f) for f in speech]

    candidates = sum(r.speech_candidate for r in results)
    assert candidates > len(results) * 0.6, (
        f"only {candidates}/{len(results)} frames were raw candidates - "
        "the model is not carrying the decision"
    )
    assert any(r.speech_started for r in results), "never detected an onset"


def test_silence_after_speech_closes_the_run_via_the_hangover(vad, speech) -> None:
    """The run closes exactly one hangover after the last speech frame.

    Counted from the detector's own silence run rather than from the end of
    the recording: the fixture's tail is already quiet, so several frames of
    hangover are spent before the first synthetic silence arrives. Asserting
    on wall position instead would be asserting on where the trim landed.
    """
    last = None
    for f in speech:
        last = vad.process(f)
    assert vad.is_speaking
    already_silent = last.consecutive_silence

    closed_after = None
    for i in range(1, 200):
        if vad.process(QUIET_FRAME).speech_ended:
            closed_after = i
            break

    assert closed_after is not None, "speech never ended"
    assert already_silent + closed_after == vad.hangover_frames


# --------------------------------------------------------------------------- #
#  Does it fit in the frame budget
# --------------------------------------------------------------------------- #


def test_it_is_cheap_enough_for_the_audio_callback(vad, speech) -> None:
    """The detector runs 50x a second on every concurrent call.

    Measured at ~0.3 ms per inference on a development laptop. The ceiling here
    is deliberately loose - it is a regression guard against something that
    would stall the callback, not a benchmark.
    """
    vad.process(speech[0])  # first call warms the graph

    worst = 0.0
    for f in speech:
        t0 = time.perf_counter()
        vad.process(f)
        worst = max(worst, (time.perf_counter() - t0) * 1000)

    assert worst < 10.0, f"worst frame took {worst:.2f}ms of a 20ms budget"


def test_every_frame_gets_a_verdict_despite_the_window_mismatch(vad, speech) -> None:
    """512-sample windows against 20 ms (320-sample) frames.

    The detector buffers and carries the last probability forward, so callers
    still get exactly one verdict per frame. If this ever became one verdict
    per *window*, the hangover counters and the trace would silently move off
    the 20 ms grid that everything downstream assumes.
    """
    results = [vad.process(f) for f in speech]
    assert len(results) == len(speech)

    # Probability only moves on inference boundaries: 320 samples in, 512 per
    # window, so it should update on roughly five frames in eight and hold
    # steady on the rest.
    changes = sum(1 for a, b in zip(results, results[1:]) if a.snr != b.snr)
    assert 0.4 < changes / len(results) < 0.8, f"probability changed on {changes}/{len(results)}"


# --------------------------------------------------------------------------- #
#  Contract with the rest of the engine
# --------------------------------------------------------------------------- #


def test_diagnostics_reconstruct_the_real_decision(vad, speech) -> None:
    """Same invariant the energy detector is held to.

    If these disagree, the debugger is describing a detector other than the one
    that ran, which is worse than no debugger at all.
    """
    for f in speech:
        r = vad.process(f)
        assert r.speech_candidate == (r.energy_pass and r.snr_pass)
        assert r.snr_pass == (r.snr >= r.active_ratio)


def test_hysteresis_is_visible_in_the_reported_threshold(vad, speech) -> None:
    seen = {vad.process(f).active_ratio for f in speech}
    assert vad.start_threshold in seen
    assert vad.continue_threshold in seen, "never reported the continue threshold"


def test_all_four_states_occur(vad, speech) -> None:
    seen = set()
    for _ in range(25):
        seen.add(vad.process(QUIET_FRAME).state_after)
    for f in speech:
        seen.add(vad.process(f).state_after)
    for _ in range(60):
        seen.add(vad.process(QUIET_FRAME).state_after)
    assert seen == set(VADState)


def test_config_snapshot_matches_the_live_object(vad) -> None:
    cfg = vad.config_snapshot()
    assert cfg["algorithm"] == "silero-onnx"
    assert cfg["start_ratio"] == vad.start_threshold
    assert cfg["continue_ratio"] == vad.continue_threshold
    assert cfg["hangover_frames"] == vad.hangover_frames
    assert cfg["window_samples"] == silero.WINDOW_SAMPLES
    assert cfg["context_samples"] == silero.CONTEXT_SAMPLES


def test_the_sensitivity_slider_moves_the_thresholds() -> None:
    """The dashboard's one knob must still mean something."""
    low = silero.load(sensitivity=0.0).config_snapshot()
    mid = silero.load(sensitivity=0.5).config_snapshot()
    high = silero.load(sensitivity=1.0).config_snapshot()

    assert low["start_ratio"] > mid["start_ratio"] > high["start_ratio"]
    # ...but always inside the band where the model actually separates the two
    # classes. Silence sits near 0.006 and speech near 0.73, so a slider that
    # ran to 0.0 or 1.0 would only ever produce a detector that hears
    # everything or nothing.
    assert 0.2 <= high["start_ratio"] and low["start_ratio"] <= 0.8


def test_reset_returns_it_to_a_cold_start(vad, speech) -> None:
    for f in speech:
        vad.process(f)
    assert vad.is_speaking

    vad.reset()
    assert not vad.is_speaking
    # Recurrent state is cleared too, so the first frame after a reset is not
    # coloured by the previous call.
    assert vad.process(QUIET_FRAME).snr < 0.1


# --------------------------------------------------------------------------- #
#  Degradation
# --------------------------------------------------------------------------- #


def test_a_missing_model_falls_back_rather_than_raising(caplog) -> None:
    """A bad install must cost the neural detector, not the call."""
    assert silero.load(sensitivity=0.5, model_path="does-not-exist.onnx") is None
    assert "falling back" in caplog.text.lower()


def test_the_session_uses_silero_when_it_is_available() -> None:
    """The wiring, not just the class."""
    from core.engine.session import VoiceSession
    from core.engine.silero import SileroVAD
    from tests.test_engine import CREDENTIALS, build_config

    session = VoiceSession("call-silero", build_config(), CREDENTIALS)
    assert isinstance(session.vad, SileroVAD)
    assert session.vad_trace.config["algorithm"] == "silero-onnx"


def test_an_unsupported_sample_rate_is_refused() -> None:
    """Silero v5 is a 16 kHz model. Resampling belongs upstream, where the
    transport already knows the format, not hidden inside the detector."""
    assert silero.load(sensitivity=0.5, sample_rate=8_000) is None
