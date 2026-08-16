"""VAD telemetry: recording, encoding and decoding.

The detector runs 50 times a second on every concurrent call, inside the audio
callback. That budget shapes every decision in this file:

* **Appending must be O(1) and allocation-free in steady state.** Frames land
  in preallocated ``array`` buffers - no dicts, no dataclasses, no strings.
* **Nothing here awaits, opens a socket or touches a database.** The recorder
  is a buffer; shipping is somebody else's job, on somebody else's task.
* **Every buffer is bounded.** A worker whose control plane has gone away must
  leak nothing. When the ceiling is reached the *oldest* chunk is dropped, on
  the same reasoning the monitor reporter already uses: during an outage the
  recent past is worth more than the distant past.

Storage is columnar and compressed rather than one JSON object per frame. A
three-minute call is ~9,000 frames; as JSON that is roughly 1.8 MB, which is
not something to weld onto a row that gets rewritten. Columnar puts each
signal in its own contiguous run, and because energy and the noise floor move
smoothly, zlib gets them down to about 55 KB - some thirty times better - with
no loss of fidelity at all.

The wire format is versioned. Decoding a trace recorded by an older worker
must keep working, because the whole point of the exercise is to be able to
read calls recorded months ago.
"""

from __future__ import annotations

import base64
import sys
import time
import zlib
from array import array
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # pragma: no cover - typing only
    from core.engine.vad import VADResult

# Telemetry deliberately imports nothing from core.engine at runtime. The
# dependency runs one way - the engine records into telemetry, never the
# reverse - and importing back would make `core.engine` and `core.telemetry`
# a cycle that only resolves by luck of import order.
#
# The consequence is that the state names are duplicated here as plain
# strings. `test_vad_telemetry` asserts they still match `VADState` exactly,
# so the duplication cannot drift silently.
_QUIET, _STARTING, _SPEAKING, _STOPPING = "quiet", "starting", "speaking", "stopping"

#: Wire format. Bump on any change to column order, count or dtype.
TRACE_FORMAT_VERSION = 1

#: Frames per sealed chunk. 250 x 20ms = 5s: long enough that per-chunk
#: overhead is irrelevant and compression has something to work with, short
#: enough that a crashed worker loses only a few seconds of trace.
CHUNK_FRAMES = 250

#: Sealed-but-unshipped chunks held before the oldest is dropped. 240 chunks
#: is 20 minutes of trace, far beyond any plausible control-plane outage
#: during a single call.
MAX_PENDING_CHUNKS = 240

# -- flag bits ---------------------------------------------------------------
# One byte carries every boolean. Storing seven separate columns of 0/1 would
# cost seven times as much before compression and no more information.
F_ENERGY_PASS = 1 << 0
F_SNR_PASS = 1 << 1
F_CANDIDATE = 1 << 2
F_IN_SPEECH = 1 << 3
F_STARTED = 1 << 4
F_ENDED = 1 << 5
#: Which side of the hysteresis the threshold came from, so `active_ratio` can
#: be reconstructed exactly rather than guessed from the state.
F_CONTINUE_RATIO = 1 << 6
#: Was the agent audible to the caller while this frame was measured? Carried
#: per frame because echo and false barge-in are only diagnosable by lining
#: the two up, and reconstructing it later from coarse events loses the edges.
F_AGENT_AUDIBLE = 1 << 7

_STATE_NAMES: tuple[str, ...] = (_QUIET, _STARTING, _SPEAKING, _STOPPING)
_STATE_CODES: dict[str, int] = {name: i for i, name in enumerate(_STATE_NAMES)}

#: SNR is unbounded when the floor collapses toward silence. Clamped so it
#: survives float32 and so one pathological frame cannot wreck a chart's
#: y-axis. Well above any ratio the detector compares against.
_SNR_CEILING = 1000.0

_LITTLE_ENDIAN = sys.byteorder == "little"


def _to_le(buf: "array[Any]") -> bytes:
    """Serialise little-endian regardless of the recording machine."""
    if _LITTLE_ENDIAN:
        return buf.tobytes()
    copy = array(buf.typecode, buf)
    copy.byteswap()
    return copy.tobytes()


def _from_le(typecode: str, raw: bytes) -> "array[Any]":
    buf = array(typecode)
    buf.frombytes(raw)
    if not _LITTLE_ENDIAN:
        buf.byteswap()
    return buf


@dataclass
class VADChunk:
    """A sealed, compressed run of frames, ready to ship."""

    seq: int
    frame_count: int
    #: Call-relative milliseconds of the first frame in this chunk.
    start_ms: float
    frame_ms: float
    payload: bytes

    def to_wire(self) -> dict[str, Any]:
        return {
            "v": TRACE_FORMAT_VERSION,
            "seq": self.seq,
            "frames": self.frame_count,
            "start_ms": round(self.start_ms, 3),
            "frame_ms": self.frame_ms,
            "codec": "zlib-columnar-v1",
            "payload": base64.b64encode(self.payload).decode("ascii"),
        }


class VADTraceRecorder:
    """Collects per-frame VAD diagnostics for one call.

    Used from the audio callback. Every method here is synchronous and cheap;
    if that ever stops being true, this file is the bug.
    """

    def __init__(
        self,
        *,
        call_id: str,
        session_id: str = "",
        agent_id: str = "",
        config: dict[str, Any] | None = None,
        frame_ms: float = 20.0,
        chunk_frames: int = CHUNK_FRAMES,
        max_pending: int = MAX_PENDING_CHUNKS,
        enabled: bool = True,
    ) -> None:
        self.call_id = call_id
        self.session_id = session_id
        self.agent_id = agent_id
        self.config = dict(config or {})
        self.frame_ms = frame_ms
        self.chunk_frames = max(1, chunk_frames)
        self.max_pending = max(1, max_pending)
        self.enabled = enabled

        #: Wall clock at construction, i.e. frame 0. Transcript and event
        #: timestamps are epoch seconds; without this anchor the debugger can
        #: only *guess* how the two timelines line up, and a guess is useless
        #: for exactly the question the overlay exists to answer - did STT hear
        #: what VAD saw, at the same moment?
        self.started_epoch = time.time()

        self.frame_index = 0
        self.dropped_chunks = 0
        self._seq = 0
        self._chunk_start_index = 0
        self._pending: list[VADChunk] = []

        self._new_columns()

        #: Untouched by the encoder - a small window kept in plain floats for
        #: the live stream, which wants the newest frames now and does not
        #: want to decompress anything to get them.
        self._live: list[dict[str, Any]] = []

    # -- recording ---------------------------------------------------------

    def _new_columns(self) -> None:
        self._energy: array[float] = array("f")
        self._floor: array[float] = array("f")
        self._snr: array[float] = array("f")
        self._speech_run: array[int] = array("H")
        self._silence_run: array[int] = array("H")
        self._flags: array[int] = array("B")
        self._state: array[int] = array("B")

    def record(self, result: "VADResult", *, agent_audible: bool = False) -> None:
        """Append one frame. Called once per 20 ms, per call, in the hot path."""
        if not self.enabled:
            return

        flags = 0
        if result.energy_pass:
            flags |= F_ENERGY_PASS
        if result.snr_pass:
            flags |= F_SNR_PASS
        if result.speech_candidate:
            flags |= F_CANDIDATE
        if result.is_speech:
            flags |= F_IN_SPEECH
        if result.speech_started:
            flags |= F_STARTED
        if result.speech_ended:
            flags |= F_ENDED
        if str(result.state_before) in (_SPEAKING, _STOPPING):
            flags |= F_CONTINUE_RATIO
        if agent_audible:
            flags |= F_AGENT_AUDIBLE

        self._energy.append(result.energy)
        self._floor.append(result.noise_floor)
        self._snr.append(min(result.snr, _SNR_CEILING))
        # Runs are clamped to the uint16 ceiling. 65,535 frames is 21 minutes
        # of unbroken silence; the counter saturating there loses nothing a
        # debugger would act on.
        self._speech_run.append(min(result.consecutive_speech, 65_535))
        self._silence_run.append(min(result.consecutive_silence, 65_535))
        self._flags.append(flags)
        self._state.append(_STATE_CODES.get(str(result.state_after), 0))

        self.frame_index += 1

        if len(self._energy) >= self.chunk_frames:
            self._seal()

    def record_live(self, result: "VADResult", *, agent_audible: bool = False) -> None:
        """Record, and additionally keep the frame in the live window.

        Separate entry point so a deployment that only wants durable traces
        pays nothing for the live view.
        """
        self.record(result, agent_audible=agent_audible)
        if not self.enabled:
            return
        self._live.append(
            {
                "i": self.frame_index - 1,
                "t": round((self.frame_index - 1) * self.frame_ms, 1),
                "e": round(result.energy, 6),
                "nf": round(result.noise_floor, 6),
                "snr": round(min(result.snr, _SNR_CEILING), 3),
                "r": round(result.active_ratio, 3),
                "ep": result.energy_pass,
                "sp": result.snr_pass,
                "sc": result.speech_candidate,
                "sa": result.is_speech,
                "st": _STATE_CODES.get(str(result.state_after), 0),
                "cs": result.consecutive_speech,
                "cq": result.consecutive_silence,
                "ag": agent_audible,
                **({"s1": True} if result.speech_started else {}),
                **({"s0": True} if result.speech_ended else {}),
            }
        )
        # The publisher drains this every ~200ms. If it has stalled, cap the
        # window rather than growing: live data that old is not live.
        if len(self._live) > 2_000:
            del self._live[:-1_000]

    # -- draining ----------------------------------------------------------

    def _seal(self) -> None:
        if not self._energy:
            return
        raw = b"".join(
            (
                _to_le(self._energy),
                _to_le(self._floor),
                _to_le(self._snr),
                _to_le(self._speech_run),
                _to_le(self._silence_run),
                _to_le(self._flags),
                _to_le(self._state),
            )
        )
        chunk = VADChunk(
            seq=self._seq,
            frame_count=len(self._energy),
            start_ms=self._chunk_start_index * self.frame_ms,
            frame_ms=self.frame_ms,
            # Level 6 measured at roughly 30x on real traces; level 9 buys
            # about 3% more for several times the CPU, which is not a trade
            # worth making on a worker that is also decoding audio.
            payload=zlib.compress(raw, 6),
        )
        self._seq += 1
        self._chunk_start_index = self.frame_index
        self._new_columns()

        self._pending.append(chunk)
        while len(self._pending) > self.max_pending:
            self._pending.pop(0)
            self.dropped_chunks += 1

    def flush(self) -> None:
        """Seal a partial chunk. Called at end of call, not per frame."""
        self._seal()

    def drain_chunks(self) -> list[VADChunk]:
        """Hand over every sealed chunk and forget them."""
        chunks, self._pending = self._pending, []
        return chunks

    def drain_live(self) -> list[dict[str, Any]]:
        """Hand over the live window and forget it."""
        window, self._live = self._live, []
        return window

    # -- description -------------------------------------------------------

    def header(self) -> dict[str, Any]:
        """Everything needed to interpret the chunks, including the config."""
        return {
            "format_version": TRACE_FORMAT_VERSION,
            "call_id": self.call_id,
            "session_id": self.session_id,
            "agent_id": self.agent_id,
            "frame_ms": self.frame_ms,
            "started_epoch": self.started_epoch,
            "frames": self.frame_index,
            "dropped_chunks": self.dropped_chunks,
            "config": self.config,
        }


# -- decoding ----------------------------------------------------------------


@dataclass
class VADFrame:
    """One decoded frame. Built only on the read path, never on the hot path."""

    index: int
    t_ms: float
    energy: float
    noise_floor: float
    snr: float
    active_ratio: float
    energy_pass: bool
    snr_pass: bool
    speech_candidate: bool
    speech_active: bool
    speech_started: bool
    speech_ended: bool
    agent_audible: bool
    consecutive_speech: int
    consecutive_silence: int
    state: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "i": self.index,
            "t": round(self.t_ms, 1),
            "e": round(self.energy, 6),
            "nf": round(self.noise_floor, 6),
            "snr": round(self.snr, 3),
            "r": round(self.active_ratio, 3),
            "ep": self.energy_pass,
            "sp": self.snr_pass,
            "sc": self.speech_candidate,
            "sa": self.speech_active,
            "s1": self.speech_started,
            "s0": self.speech_ended,
            "ag": self.agent_audible,
            "cs": self.consecutive_speech,
            "cq": self.consecutive_silence,
            "st": self.state,
        }


def decode_chunk(
    payload: bytes,
    *,
    frame_count: int,
    start_ms: float,
    frame_ms: float,
    start_index: int = 0,
    start_ratio: float = 0.0,
    continue_ratio: float = 0.0,
) -> list[VADFrame]:
    """Inflate one chunk back into frames.

    ``start_ratio``/``continue_ratio`` come from the recorded config: the
    threshold in force per frame is reconstructed from the hysteresis flag
    rather than stored, which saves a whole float32 column.
    """
    raw = zlib.decompress(payload)

    f32 = frame_count * 4
    u16 = frame_count * 2
    offsets = [0, f32, f32 * 2, f32 * 3, f32 * 3 + u16, f32 * 3 + u16 * 2]
    energy = _from_le("f", raw[offsets[0] : offsets[1]])
    floor = _from_le("f", raw[offsets[1] : offsets[2]])
    snr = _from_le("f", raw[offsets[2] : offsets[3]])
    speech_run = _from_le("H", raw[offsets[3] : offsets[4]])
    silence_run = _from_le("H", raw[offsets[4] : offsets[5]])
    flags = _from_le("B", raw[offsets[5] : offsets[5] + frame_count])
    state = _from_le("B", raw[offsets[5] + frame_count : offsets[5] + frame_count * 2])

    out: list[VADFrame] = []
    for i in range(frame_count):
        fl = flags[i]
        out.append(
            VADFrame(
                index=start_index + i,
                t_ms=start_ms + i * frame_ms,
                energy=energy[i],
                noise_floor=floor[i],
                snr=snr[i],
                active_ratio=continue_ratio if fl & F_CONTINUE_RATIO else start_ratio,
                energy_pass=bool(fl & F_ENERGY_PASS),
                snr_pass=bool(fl & F_SNR_PASS),
                speech_candidate=bool(fl & F_CANDIDATE),
                speech_active=bool(fl & F_IN_SPEECH),
                speech_started=bool(fl & F_STARTED),
                speech_ended=bool(fl & F_ENDED),
                agent_audible=bool(fl & F_AGENT_AUDIBLE),
                consecutive_speech=speech_run[i],
                consecutive_silence=silence_run[i],
                state=_STATE_NAMES[state[i]] if state[i] < len(_STATE_NAMES) else "quiet",
            )
        )
    return out


def decode_chunks(
    chunks: list[dict[str, Any]],
    *,
    config: dict[str, Any] | None = None,
) -> list[VADFrame]:
    """Inflate an ordered list of wire chunks into one frame timeline."""
    cfg = config or {}
    start_ratio = float(cfg.get("start_ratio", 0.0))
    continue_ratio = float(cfg.get("continue_ratio", 0.0))

    frames: list[VADFrame] = []
    index = 0
    for chunk in sorted(chunks, key=lambda c: c.get("seq", 0)):
        payload = chunk.get("payload")
        blob = base64.b64decode(payload) if isinstance(payload, str) else payload
        if not blob:
            continue
        count = int(chunk.get("frames", 0))
        frames.extend(
            decode_chunk(
                blob,
                frame_count=count,
                start_ms=float(chunk.get("start_ms", 0.0)),
                frame_ms=float(chunk.get("frame_ms", 20.0)),
                start_index=index,
                start_ratio=start_ratio,
                continue_ratio=continue_ratio,
            )
        )
        index += count
    return frames
