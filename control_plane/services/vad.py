"""Storage, aggregation and analysis of VAD traces.

Three jobs, in the order the data meets them:

1. **Ingest.** Take compressed chunks off a worker, store them verbatim, and
   compute the rollup once so the debugger's header is a single row read.
2. **Serve.** Answer a request for a time range at a resolution suited to the
   zoom level. A twenty-minute call is 60,000 frames; shipping all of them to
   draw a 1,200-pixel chart is waste, and shipping a naive average is a lie.
3. **Flag.** Point at regions worth a human look. Everything here is a
   *candidate*, never a diagnosis - the detector may well be behaving
   correctly and the audio may simply be difficult.

The one rule the downsampler must never break: **a transition may not be
aggregated away.** Mean-averaging a bucket that contains a speech_started
produces a chart that says nothing happened. Buckets therefore carry min, max
and mean for continuous signals and an OR for edges, so zooming out loses
precision but never loses an event.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import VadChunk, VadSession
from core.telemetry.vad_trace import VADFrame, decode_chunk

logger = logging.getLogger(__name__)

#: Ceiling on points returned for one chart request. 2,000 is comfortably more
#: than any real chart width; beyond it the client is asking for data it cannot
#: draw and the cost is all ours.
MAX_POINTS = 2_000

#: Below this many frames in the requested window there is nothing to gain
#: from bucketing - return them raw.
RAW_THRESHOLD = 1_500


# --------------------------------------------------------------------------- #
#  Ingest
# --------------------------------------------------------------------------- #


async def ingest_chunks(
    session: AsyncSession,
    call_id: str,
    *,
    header: dict[str, Any],
    chunks: list[dict[str, Any]],
    workspace_id: str,
) -> VadSession:
    """Persist a batch of chunks and refresh the call's rollup.

    Idempotent on ``(call_id, seq)``: a worker that retries after a failed
    upload re-sends chunks it already delivered, and duplicating them would
    corrupt the timeline.
    """
    row = await _session_row(session, call_id)
    if row is None:
        row = VadSession(call_id=call_id, workspace_id=workspace_id)
        session.add(row)

    config = dict(header.get("config") or {})
    row.agent_id = header.get("agent_id") or row.agent_id
    row.format_version = int(header.get("format_version", 1))
    row.frame_ms = float(header.get("frame_ms", 20.0))
    row.started_epoch = float(header.get("started_epoch", row.started_epoch or 0.0))
    row.algorithm = str(config.get("algorithm", ""))
    row.config_version = int(config.get("config_version", 0))
    row.config = config
    row.dropped_chunks = int(header.get("dropped_chunks", row.dropped_chunks or 0))

    existing = set(
        (
            await session.execute(select(VadChunk.seq).where(VadChunk.call_id == call_id))
        ).scalars()
    )

    for chunk in chunks:
        seq = int(chunk.get("seq", -1))
        if seq < 0 or seq in existing:
            continue
        payload = chunk.get("payload")
        blob = _as_bytes(payload)
        if not blob:
            continue
        session.add(
            VadChunk(
                workspace_id=row.workspace_id,
                call_id=call_id,
                seq=seq,
                frame_count=int(chunk.get("frames", 0)),
                start_ms=float(chunk.get("start_ms", 0.0)),
                frame_ms=float(chunk.get("frame_ms", row.frame_ms)),
                codec=str(chunk.get("codec", "zlib-columnar-v1")),
                payload=blob,
            )
        )
        existing.add(seq)

    await session.flush()

    # The rollup is only meaningful over the whole call, so it is recomputed
    # from everything stored so far rather than from this batch. Ingest runs a
    # few times a minute per call, not per frame.
    frames = await load_frames(session, call_id, config=config)
    row.frame_count = len(frames)
    row.summary = summarise(frames, config=config, frame_ms=row.frame_ms)
    row.issues = find_issues(frames, config=config, frame_ms=row.frame_ms)
    await session.flush()
    return row


def _as_bytes(payload: Any) -> bytes:
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, str):
        import base64

        try:
            return base64.b64decode(payload)
        except Exception:  # noqa: BLE001
            logger.warning("undecodable vad chunk payload")
            return b""
    return b""


async def _session_row(session: AsyncSession, call_id: str) -> VadSession | None:
    return (
        await session.execute(select(VadSession).where(VadSession.call_id == call_id))
    ).scalar_one_or_none()


async def get_session_row(session: AsyncSession, call_id: str) -> VadSession | None:
    return await _session_row(session, call_id)


async def purge(session: AsyncSession, call_id: str) -> int:
    """Drop a call's trace. Retention is enforced by whoever calls this."""
    result = await session.execute(delete(VadChunk).where(VadChunk.call_id == call_id))
    await session.execute(delete(VadSession).where(VadSession.call_id == call_id))
    return int(result.rowcount or 0)


# --------------------------------------------------------------------------- #
#  Reading
# --------------------------------------------------------------------------- #


async def load_frames(
    session: AsyncSession,
    call_id: str,
    *,
    config: dict[str, Any] | None = None,
    from_ms: float | None = None,
    to_ms: float | None = None,
) -> list[VADFrame]:
    """Decode frames for a call, optionally limited to a window.

    Only chunks overlapping the window are inflated, which is what makes
    zooming into one second of a long call cheap: the row filter does the work
    before any decompression happens.
    """
    query = select(VadChunk).where(VadChunk.call_id == call_id)
    if from_ms is not None:
        # A chunk qualifies if it *ends* at or after the window start.
        query = query.where(
            VadChunk.start_ms + VadChunk.frame_count * VadChunk.frame_ms >= from_ms
        )
    if to_ms is not None:
        query = query.where(VadChunk.start_ms <= to_ms)
    query = query.order_by(VadChunk.seq)

    rows = list((await session.execute(query)).scalars())
    if not rows:
        return []

    cfg = config
    if cfg is None:
        row = await _session_row(session, call_id)
        cfg = dict(row.config) if row else {}

    start_ratio = float(cfg.get("start_ratio", 0.0))
    continue_ratio = float(cfg.get("continue_ratio", 0.0))

    frames: list[VADFrame] = []
    for row in rows:
        try:
            frames.extend(
                decode_chunk(
                    row.payload,
                    frame_count=row.frame_count,
                    start_ms=row.start_ms,
                    frame_ms=row.frame_ms,
                    start_index=int(row.start_ms / row.frame_ms) if row.frame_ms else 0,
                    start_ratio=start_ratio,
                    continue_ratio=continue_ratio,
                )
            )
        except Exception:  # noqa: BLE001
            # One corrupt chunk must not make the rest of the call unreadable.
            logger.warning("undecodable vad chunk %s/%s", call_id, row.seq)

    if from_ms is not None:
        frames = [f for f in frames if f.t_ms >= from_ms]
    if to_ms is not None:
        frames = [f for f in frames if f.t_ms <= to_ms]
    return frames


def downsample(frames: list[VADFrame], max_points: int = MAX_POINTS) -> dict[str, Any]:
    """Bucket frames to at most ``max_points``, preserving every transition.

    Continuous signals keep min/max/mean so a spike that lasted two frames is
    still visible when the whole call is on screen. Edges are OR-ed, so a
    speech boundary inside a bucket is reported by that bucket. Anything else
    would draw a chart that disagrees with the raw data underneath it.
    """
    if not frames:
        return {"resolution_ms": 0.0, "bucketed": False, "points": []}

    frame_ms = frames[1].t_ms - frames[0].t_ms if len(frames) > 1 else 20.0

    if len(frames) <= max(1, max_points) or len(frames) <= RAW_THRESHOLD:
        return {
            "resolution_ms": frame_ms,
            "bucketed": False,
            "points": [f.to_dict() for f in frames],
        }

    size = (len(frames) + max_points - 1) // max_points
    points: list[dict[str, Any]] = []

    for start in range(0, len(frames), size):
        bucket = frames[start : start + size]
        energies = [f.energy for f in bucket]
        snrs = [f.snr for f in bucket]
        floors = [f.noise_floor for f in bucket]
        # The bucket's state is the one it *ends* in, so a run of states reads
        # as a step function rather than dissolving into whichever happened to
        # be most common.
        last = bucket[-1]
        points.append(
            {
                "i": bucket[0].index,
                "t": round(bucket[0].t_ms, 1),
                "n": len(bucket),
                "e": round(sum(energies) / len(energies), 6),
                "e_min": round(min(energies), 6),
                "e_max": round(max(energies), 6),
                "nf": round(sum(floors) / len(floors), 6),
                "snr": round(sum(snrs) / len(snrs), 3),
                "snr_min": round(min(snrs), 3),
                "snr_max": round(max(snrs), 3),
                "r": round(last.active_ratio, 3),
                "st": last.state,
                "sa": any(f.speech_active for f in bucket),
                "s1": any(f.speech_started for f in bucket),
                "s0": any(f.speech_ended for f in bucket),
                "ag": any(f.agent_audible for f in bucket),
                # Fail counts rather than a boolean: "3 of 25 frames failed the
                # SNR test" is a different situation from "all 25 did".
                "ep_fail": sum(1 for f in bucket if not f.energy_pass),
                "sp_fail": sum(1 for f in bucket if not f.snr_pass),
                "cs": last.consecutive_speech,
                "cq": last.consecutive_silence,
            }
        )

    return {
        "resolution_ms": round(frame_ms * size, 1),
        "bucketed": True,
        "bucket_frames": size,
        "points": points,
    }


# --------------------------------------------------------------------------- #
#  Segments, summary, issues
# --------------------------------------------------------------------------- #


def speech_segments(frames: list[VADFrame], *, frame_ms: float = 20.0) -> list[dict[str, Any]]:
    """Contiguous runs where the detector reported speech."""
    segments: list[dict[str, Any]] = []
    open_at: float | None = None
    open_index = 0

    for i, f in enumerate(frames):
        if f.speech_started and open_at is None:
            open_at, open_index = f.t_ms, i
        elif f.speech_ended and open_at is not None:
            segments.append(_segment(frames, open_index, i, open_at, f.t_ms, frame_ms))
            open_at = None

    if open_at is not None:
        last = frames[-1]
        segments.append(
            _segment(frames, open_index, len(frames) - 1, open_at, last.t_ms, frame_ms, open=True)
        )
    return segments


def _segment(
    frames: list[VADFrame],
    i0: int,
    i1: int,
    t0: float,
    t1: float,
    frame_ms: float,
    open: bool = False,
) -> dict[str, Any]:
    window = frames[i0 : i1 + 1] or [frames[i0]]
    energies = [f.energy for f in window]
    agent = sum(1 for f in window if f.agent_audible)
    return {
        "start_ms": round(t0, 1),
        "end_ms": round(t1, 1),
        "duration_ms": round(t1 - t0 + frame_ms, 1),
        "frames": len(window),
        "peak_energy": round(max(energies), 6),
        "median_energy": round(sorted(energies)[len(energies) // 2], 6),
        "mean_snr": round(sum(f.snr for f in window) / len(window), 3),
        "agent_audible_frames": agent,
        "agent_overlap": round(agent / len(window), 3),
        "open": open,
    }


def summarise(
    frames: list[VADFrame], *, config: dict[str, Any], frame_ms: float = 20.0
) -> dict[str, Any]:
    """Rollup for the header of the debugger."""
    if not frames:
        return {"frames": 0}

    segments = speech_segments(frames, frame_ms=frame_ms)
    durations = [s["duration_ms"] for s in segments]
    speech_frames = sum(1 for f in frames if f.speech_active)
    min_energy = float(config.get("min_energy", 0.0))

    gaps: list[float] = []
    for prev, nxt in zip(segments, segments[1:]):
        gaps.append(nxt["start_ms"] - prev["end_ms"])

    # Frames that failed only on SNR - loud enough, but not far enough above
    # the floor. The classic background-noise signature.
    energy_only = sum(1 for f in frames if f.energy_pass and not f.snr_pass)
    near = sum(1 for f in frames if min_energy and 0.8 * min_energy <= f.energy <= 1.25 * min_energy)

    return {
        "frames": len(frames),
        "duration_ms": round(frames[-1].t_ms - frames[0].t_ms + frame_ms, 1),
        "speech_ms": round(speech_frames * frame_ms, 1),
        "silence_ms": round((len(frames) - speech_frames) * frame_ms, 1),
        "speech_ratio": round(speech_frames / len(frames), 4),
        "segments": len(segments),
        "avg_segment_ms": round(sum(durations) / len(durations), 1) if durations else 0.0,
        "longest_segment_ms": round(max(durations), 1) if durations else 0.0,
        "shortest_segment_ms": round(min(durations), 1) if durations else 0.0,
        "avg_gap_ms": round(sum(gaps) / len(gaps), 1) if gaps else 0.0,
        "energy_mean": round(sum(f.energy for f in frames) / len(frames), 6),
        "energy_peak": round(max(f.energy for f in frames), 6),
        "noise_floor_mean": round(sum(f.noise_floor for f in frames) / len(frames), 6),
        "noise_floor_min": round(min(f.noise_floor for f in frames), 6),
        "noise_floor_max": round(max(f.noise_floor for f in frames), 6),
        "snr_mean": round(sum(f.snr for f in frames) / len(frames), 3),
        "energy_pass_only_frames": energy_only,
        "near_threshold_frames": near,
        "near_threshold_ms": round(near * frame_ms, 1),
        "agent_audible_ms": round(sum(1 for f in frames if f.agent_audible) * frame_ms, 1),
        "speech_during_agent_ms": round(
            sum(1 for f in frames if f.agent_audible and f.speech_active) * frame_ms, 1
        ),
    }


# -- investigation candidates ------------------------------------------------
#
# Named "candidate" throughout on purpose. Each of these is a pattern that is
# *sometimes* a defect and *sometimes* the detector doing its job on hard
# audio. Presenting them as proven bugs would send an engineer chasing the VAD
# when the real problem was a noisy line.

#: A speech run this short is more often a door slam than a word.
SHORT_SPEECH_MS = 100.0
#: Transitions inside this window, above the count below, reads as flapping.
FLAP_WINDOW_MS = 1_000.0
FLAP_MIN_TRANSITIONS = 4
#: Consecutive SNR-only failures worth pointing at.
NOISE_RUN_FRAMES = 15
#: Fraction of a speech segment overlapping agent audio before it is suspect.
ECHO_OVERLAP = 0.6


def find_issues(
    frames: list[VADFrame], *, config: dict[str, Any], frame_ms: float = 20.0
) -> list[dict[str, Any]]:
    """Regions worth a human look, newest analysis rules first."""
    if not frames:
        return []

    issues: list[dict[str, Any]] = []
    segments = speech_segments(frames, frame_ms=frame_ms)
    min_energy = float(config.get("min_energy", 0.0))
    hangover_frames = int(config.get("hangover_frames", 0))
    # Two detectors write these traces. Most rules read the same either way -
    # a run that flaps is a run that flaps - but the ones that explain
    # *why* in terms of an adaptive floor only make sense for the energy VAD.
    neural = str(config.get("algorithm", "")) == "silero-onnx"
    signal = "the model" if neural else "the SNR threshold"

    def add(kind: str, t0: float, t1: float, title: str, detail: str, severity: str) -> None:
        issues.append(
            {
                "kind": kind,
                "start_ms": round(t0, 1),
                "end_ms": round(t1, 1),
                "title": title,
                "detail": detail,
                "severity": severity,
            }
        )

    # 1. Very short speech events.
    for s in segments:
        if s["duration_ms"] < SHORT_SPEECH_MS:
            add(
                "short_speech",
                s["start_ms"],
                s["end_ms"],
                "Very short speech event",
                f"Speech was held for {s['duration_ms']:.0f} ms, under the {SHORT_SPEECH_MS:.0f} ms "
                "a syllable usually needs. A transient rather than a word is one explanation.",
                "warn",
            )

    # 2. Flapping: many boundaries inside a short window.
    edges = [f.t_ms for f in frames if f.speech_started or f.speech_ended]
    i = 0
    while i < len(edges):
        j = i
        while j < len(edges) and edges[j] - edges[i] <= FLAP_WINDOW_MS:
            j += 1
        if j - i >= FLAP_MIN_TRANSITIONS:
            add(
                "flapping",
                edges[i],
                edges[j - 1],
                "Possible VAD flapping",
                f"{j - i} speech boundaries inside {edges[j - 1] - edges[i]:.0f} ms. "
                "Hysteresis or onset may be too permissive for this line.",
                "warn",
            )
            i = j
        else:
            i += 1

    # 3. Speech detected while the agent was audible.
    for s in segments:
        if s["agent_overlap"] >= ECHO_OVERLAP and s["duration_ms"] >= 60:
            add(
                "echo_candidate",
                s["start_ms"],
                s["end_ms"],
                "Possible echo or false barge-in",
                f"{s['agent_overlap'] * 100:.0f}% of this speech run happened while the agent was "
                "audible. Check the transcript overlay: no matching caller words suggests "
                "playback leaking into the microphone.",
                "danger",
            )

    # 4. Audible, but not speech.
    run_start: float | None = None
    run = 0
    for f in frames:
        if f.energy_pass and not f.snr_pass:
            run_start = f.t_ms if run == 0 else run_start
            run += 1
        else:
            if run >= NOISE_RUN_FRAMES and run_start is not None:
                add(
                    "background_noise",
                    run_start,
                    f.t_ms,
                    "Possible background noise",
                    f"{run} consecutive frames were audible but did not clear {signal}. "
                    + (
                        "Something on the line is making sound that is not speech."
                        if neural
                        else "The floor had risen to meet the signal."
                    ),
                    "warn",
                )
            run = 0
    if run >= NOISE_RUN_FRAMES and run_start is not None:
        add(
            "background_noise",
            run_start,
            frames[-1].t_ms,
            "Possible background noise",
            f"{run} consecutive frames were audible but did not clear {signal}.",
            "warn",
        )

    # 5. Endpointing delay: the hangover ran to its full length.
    if hangover_frames:
        for f in frames:
            if f.speech_ended and f.consecutive_silence >= hangover_frames:
                add(
                    "endpoint_delay",
                    f.t_ms - hangover_frames * frame_ms,
                    f.t_ms,
                    "Potential endpointing delay",
                    f"Speech was held open for the full {hangover_frames * frame_ms:.0f} ms "
                    "hangover before closing. The caller had stopped that much earlier.",
                    "info",
                )

    # 6. Speech that only just cleared the bar. Energy detector only: Silero's
    # min_energy is a digital-silence guard set far below any real speech, so
    # this would never fire and, if it did, would say nothing about why.
    for s in segments:
        if neural:
            break
        if min_energy and s["median_energy"] < min_energy * 1.3 and s["duration_ms"] >= 200:
            add(
                "low_energy_speech",
                s["start_ms"],
                s["end_ms"],
                "Potential VAD sensitivity issue",
                f"Median energy {s['median_energy']:.4f} against a {min_energy:.4f} threshold. "
                "A quieter caller, or one further from the microphone, would have been missed.",
                "info",
            )

    issues.sort(key=lambda x: x["start_ms"])
    return issues
