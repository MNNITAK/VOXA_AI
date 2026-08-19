"""VAD observability: instrumentation, codec, storage, API.

The two properties worth more than the rest, and tested first:

* the instrumentation reports what the detector *actually did*, not a
  recomputation that could drift from it, and
* nothing in the telemetry path can slow, stall or break a call.

Everything else is detail.
"""

from __future__ import annotations

import asyncio
import math
import random
import struct
import time

import pytest

from control_plane.services import vad as vad_service
from core.engine.vad import VAD_CONFIG_VERSION, EnergyVAD, VADState
from core.telemetry.vad_trace import (
    _STATE_NAMES,
    VADTraceRecorder,
    decode_chunks,
)


def test_telemetry_state_names_match_the_engine_enum() -> None:
    """Guards the one duplication in the telemetry module.

    `core.telemetry` cannot import `core.engine` at runtime without creating a
    cycle, so the state names are repeated there as plain strings. If someone
    renames a state, this fails rather than every trace silently decoding to
    the wrong label.
    """
    assert set(_STATE_NAMES) == {str(s) for s in VADState}
    assert _STATE_NAMES == (
        str(VADState.QUIET),
        str(VADState.STARTING),
        str(VADState.SPEAKING),
        str(VADState.STOPPING),
    )

FRAME_SAMPLES = 320  # 20 ms at 16 kHz


def frame(amplitude: float, rnd: random.Random) -> bytes:
    return b"".join(
        struct.pack("<h", max(-32768, min(32767, int(rnd.gauss(0, amplitude)))))
        for _ in range(FRAME_SAMPLES)
    )


def conversation(rnd: random.Random, *, frames: int = 900) -> list[bytes]:
    """Quiet line with periodic loud runs - enough to exercise every state."""
    out = []
    for i in range(frames):
        loud = (i // 40) % 3 == 1
        out.append(frame(6000 if loud else 200, rnd))
    return out


# --------------------------------------------------------------------------- #
#  Instrumentation fidelity
# --------------------------------------------------------------------------- #


def test_diagnostics_reconstruct_the_real_decision() -> None:
    """energy_pass AND snr_pass must equal the candidate the detector used.

    If these ever disagree, the debugger is describing a different detector
    from the one that ran, which is worse than no debugger at all.
    """
    vad = EnergyVAD.from_sensitivity(0.5)
    rnd = random.Random(1)

    for f in conversation(rnd):
        r = vad.process(f)
        assert r.speech_candidate == (r.energy_pass and r.snr_pass)
        assert r.energy_pass == (r.energy >= vad.min_energy)
        assert r.snr_pass == (r.snr >= r.active_ratio)


def test_active_ratio_follows_hysteresis() -> None:
    """The threshold reported must be the side of the hysteresis in force."""
    vad = EnergyVAD.from_sensitivity(0.5)
    rnd = random.Random(2)
    seen_start = seen_continue = False

    for f in conversation(rnd):
        before_in_speech = vad.is_speaking
        r = vad.process(f)
        expected = vad.continue_ratio if before_in_speech else vad.start_ratio
        assert r.active_ratio == expected
        seen_start |= not before_in_speech
        seen_continue |= before_in_speech

    assert seen_start and seen_continue, "test did not exercise both ratios"


def test_state_machine_covers_all_four_states() -> None:
    vad = EnergyVAD.from_sensitivity(0.5)
    rnd = random.Random(3)
    states = {str(vad.process(f).state_after) for f in conversation(rnd)}
    assert states == {
        VADState.QUIET,
        VADState.STARTING,
        VADState.SPEAKING,
        VADState.STOPPING,
    }


def test_onset_and_hangover_are_visible_in_the_counters() -> None:
    """Speech must start exactly when the onset run reaches the threshold."""
    vad = EnergyVAD.from_sensitivity(0.5)
    rnd = random.Random(4)

    for f in conversation(rnd):
        r = vad.process(f)
        if r.speech_started:
            assert r.consecutive_speech >= vad.onset_frames
        if r.speech_ended:
            assert r.consecutive_silence >= vad.hangover_frames


def test_config_snapshot_matches_the_live_object() -> None:
    """Recorded configuration must be read off the detector, not recomputed."""
    vad = EnergyVAD.from_sensitivity(0.5)
    cfg = vad.config_snapshot()

    assert cfg["start_ratio"] == vad.start_ratio
    assert cfg["continue_ratio"] == vad.continue_ratio
    assert cfg["min_energy"] == vad.min_energy
    assert cfg["onset_frames"] == vad.onset_frames
    assert cfg["hangover_frames"] == vad.hangover_frames
    assert cfg["sensitivity"] == 0.5
    assert cfg["config_version"] >= 1
    assert cfg["algorithm"]

    # A hand-built detector must record its own values, not the mapping's.
    custom = EnergyVAD(start_ratio=9.0, min_energy=0.05)
    assert custom.config_snapshot()["start_ratio"] == 9.0


def test_the_hangover_is_pinned_to_its_chosen_value() -> None:
    """800 ms at the default sensitivity, and the version says so.

    The number is a deliberate choice, not a Vapi default - Vapi has no
    equivalent knob, and its nearest transcript-side value is 1.5 s. Pinned
    here because it is the single value this whole change turns on, and
    because a trace is only readable against the thresholds that were in
    force when it was recorded.
    """
    assert EnergyVAD.from_sensitivity(0.5).config_snapshot()["hangover_ms"] == 800
    assert EnergyVAD.from_sensitivity(0.0).config_snapshot()["hangover_ms"] == 1_000
    assert EnergyVAD.from_sensitivity(1.0).config_snapshot()["hangover_ms"] == 600

    # Bumped alongside the mapping, so an older trace is not read against it.
    assert VAD_CONFIG_VERSION == 2


# --------------------------------------------------------------------------- #
#  Codec
# --------------------------------------------------------------------------- #


def test_codec_roundtrip_is_lossless() -> None:
    vad = EnergyVAD.from_sensitivity(0.5)
    rec = VADTraceRecorder(call_id="c1", config=vad.config_snapshot(), frame_ms=20.0)
    rnd = random.Random(5)

    results = []
    for i, f in enumerate(conversation(rnd)):
        r = vad.process(f)
        results.append(r)
        rec.record(r, agent_audible=bool(i % 7 == 0))
    rec.flush()

    frames = decode_chunks(
        [c.to_wire() for c in rec.drain_chunks()], config=vad.config_snapshot()
    )
    assert len(frames) == len(results)

    for i, (src, got) in enumerate(zip(results, frames)):
        assert math.isclose(got.energy, src.energy, rel_tol=1e-6, abs_tol=1e-9)
        assert math.isclose(got.noise_floor, src.noise_floor, rel_tol=1e-6, abs_tol=1e-9)
        assert got.energy_pass == src.energy_pass
        assert got.snr_pass == src.snr_pass
        assert got.speech_candidate == src.speech_candidate
        assert got.speech_active == src.is_speech
        assert got.speech_started == src.speech_started
        assert got.speech_ended == src.speech_ended
        assert got.consecutive_speech == src.consecutive_speech
        assert got.consecutive_silence == src.consecutive_silence
        assert got.state == str(src.state_after)
        assert got.active_ratio == src.active_ratio
        assert got.agent_audible == bool(i % 7 == 0)


def test_encoding_is_far_smaller_than_json() -> None:
    import json

    vad = EnergyVAD.from_sensitivity(0.5)
    rec = VADTraceRecorder(call_id="c2", config=vad.config_snapshot())
    rnd = random.Random(6)
    results = [vad.process(f) for f in conversation(rnd, frames=3_000)]
    for r in results:
        rec.record(r)
    rec.flush()

    encoded = sum(len(c.payload) for c in rec.drain_chunks())
    naive = len(
        json.dumps(
            [
                {
                    "e": r.energy,
                    "nf": r.noise_floor,
                    "snr": r.snr,
                    "ep": r.energy_pass,
                    "sp": r.snr_pass,
                    "sa": r.is_speech,
                    "cs": r.consecutive_speech,
                    "cq": r.consecutive_silence,
                    "st": str(r.state_after),
                }
                for r in results
            ]
        )
    )
    assert encoded * 5 < naive, f"only {naive / encoded:.1f}x smaller than JSON"


def test_recorder_is_bounded_when_nothing_drains() -> None:
    """A control plane that never comes back must not grow worker memory."""
    vad = EnergyVAD.from_sensitivity(0.5)
    rec = VADTraceRecorder(
        call_id="c3", config=vad.config_snapshot(), chunk_frames=10, max_pending=5
    )
    rnd = random.Random(7)

    for f in conversation(rnd, frames=400):
        rec.record(vad.process(f))

    assert len(rec._pending) <= 5
    assert rec.dropped_chunks > 0
    # And the loss is reported rather than hidden, so the UI can say the
    # timeline has a hole instead of drawing through it.
    assert rec.header()["dropped_chunks"] == rec.dropped_chunks


def test_recording_can_be_disabled_entirely() -> None:
    vad = EnergyVAD.from_sensitivity(0.5)
    rec = VADTraceRecorder(call_id="c4", config=vad.config_snapshot(), enabled=False)
    rnd = random.Random(8)
    for f in conversation(rnd, frames=100):
        rec.record_live(vad.process(f))

    assert rec.frame_index == 0
    assert rec.drain_chunks() == []
    assert rec.drain_live() == []


# --------------------------------------------------------------------------- #
#  Performance
# --------------------------------------------------------------------------- #


def test_recording_cost_is_negligible_against_the_frame_budget() -> None:
    """Telemetry must be a rounding error on a 20 ms frame.

    Generous ceiling: the measured cost is ~1.7 us, and the bar is set at 200
    us (1% of a frame) so the test reports a real regression rather than
    noise on a loaded CI box.
    """
    vad = EnergyVAD.from_sensitivity(0.5)
    rec = VADTraceRecorder(call_id="c5", config=vad.config_snapshot())
    rnd = random.Random(9)
    results = [vad.process(f) for f in conversation(rnd, frames=2_000)]

    start = time.perf_counter()
    for r in results:
        rec.record(r)
    per_frame_us = (time.perf_counter() - start) / len(results) * 1e6

    assert per_frame_us < 200, f"{per_frame_us:.1f} us per frame"


def test_recording_never_raises_into_the_audio_path() -> None:
    """Whatever the recorder is handed, the caller must not see an exception."""
    vad = EnergyVAD.from_sensitivity(0.5)
    rec = VADTraceRecorder(call_id="c6", config=vad.config_snapshot())
    rnd = random.Random(10)

    result = vad.process(frame(5000, rnd))
    # Values a broken or exotic detector might produce.
    for energy, snr in ((float("inf"), float("inf")), (0.0, 0.0), (1e30, 1e30)):
        result.energy = energy
        result.snr = snr
        result.consecutive_speech = 10**9
        result.consecutive_silence = 10**9
        rec.record(result)

    rec.flush()
    assert rec.drain_chunks()


# --------------------------------------------------------------------------- #
#  Analysis
# --------------------------------------------------------------------------- #


def _frames_for_analysis(seed: int = 11, count: int = 900):
    vad = EnergyVAD.from_sensitivity(0.5)
    rec = VADTraceRecorder(call_id="c7", config=vad.config_snapshot())
    rnd = random.Random(seed)
    for f in conversation(rnd, frames=count):
        rec.record(vad.process(f))
    rec.flush()
    cfg = vad.config_snapshot()
    return decode_chunks([c.to_wire() for c in rec.drain_chunks()], config=cfg), cfg


def test_summary_reports_the_timeline() -> None:
    frames, cfg = _frames_for_analysis()
    summary = vad_service.summarise(frames, config=cfg)

    assert summary["frames"] == len(frames)
    assert summary["segments"] > 0
    assert summary["speech_ms"] + summary["silence_ms"] == pytest.approx(
        summary["duration_ms"], rel=0.01
    )
    assert 0 <= summary["speech_ratio"] <= 1


def test_downsampling_never_loses_a_transition() -> None:
    """The property that makes a zoomed-out chart trustworthy."""
    frames, _ = _frames_for_analysis(count=3_000)
    real_starts = sum(1 for f in frames if f.speech_started)
    real_ends = sum(1 for f in frames if f.speech_ended)
    assert real_starts > 2

    data = vad_service.downsample(frames, max_points=40)
    assert data["bucketed"]
    assert len(data["points"]) <= 40

    kept_starts = sum(1 for p in data["points"] if p["s1"])
    kept_ends = sum(1 for p in data["points"] if p["s0"])
    # Buckets can merge two transitions into one flagged bucket, so the count
    # may fall - but it must never reach zero while transitions exist, and
    # every flagged bucket must correspond to a real one.
    assert kept_starts > 0 and kept_ends > 0
    assert kept_starts <= real_starts and kept_ends <= real_ends


def test_downsampling_preserves_peaks() -> None:
    """A two-frame spike must survive being zoomed out.

    Tolerance is the wire format's own: series points are rounded to six
    decimals, which on a 0..1 energy is finer than any chart can render.
    """
    frames, _ = _frames_for_analysis(count=3_000)
    peak = max(f.energy for f in frames)
    data = vad_service.downsample(frames, max_points=30)
    assert max(p["e_max"] for p in data["points"]) == pytest.approx(peak, abs=1e-6)


def test_small_windows_come_back_at_full_resolution() -> None:
    frames, _ = _frames_for_analysis(count=300)
    data = vad_service.downsample(frames, max_points=1_200)
    assert data["bucketed"] is False
    assert len(data["points"]) == len(frames)


def test_issues_are_found_and_are_never_called_bugs() -> None:
    frames, cfg = _frames_for_analysis(count=3_000)
    issues = vad_service.find_issues(frames, config=cfg)

    for issue in issues:
        assert issue["kind"]
        assert issue["end_ms"] >= issue["start_ms"]
        assert issue["severity"] in {"info", "warn", "danger"}
        # Wording matters: these are candidates, and the copy must not assert
        # a defect the data does not prove.
        assert any(
            word in issue["title"].lower()
            for word in ("possible", "potential", "very short")
        ), issue["title"]


def test_echo_candidate_needs_agent_overlap() -> None:
    """Speech entirely during agent playback should be flagged; alone, not."""
    vad = EnergyVAD.from_sensitivity(0.5)
    cfg = vad.config_snapshot()
    rnd = random.Random(12)

    def build(agent_audible: bool):
        detector = EnergyVAD.from_sensitivity(0.5)
        rec = VADTraceRecorder(call_id="c8", config=cfg)
        for i in range(600):
            loud = 100 <= i < 300
            rec.record(
                detector.process(frame(6000 if loud else 200, rnd)),
                agent_audible=agent_audible and loud,
            )
        rec.flush()
        return decode_chunks([c.to_wire() for c in rec.drain_chunks()], config=cfg)

    with_agent = vad_service.find_issues(build(True), config=cfg)
    without = vad_service.find_issues(build(False), config=cfg)

    assert any(i["kind"] == "echo_candidate" for i in with_agent)
    assert not any(i["kind"] == "echo_candidate" for i in without)


def test_segments_bracket_the_speech_runs() -> None:
    frames, cfg = _frames_for_analysis()
    segments = vad_service.speech_segments(frames)
    assert segments
    for s in segments:
        assert s["end_ms"] >= s["start_ms"]
        assert s["duration_ms"] > 0
        assert s["frames"] > 0
