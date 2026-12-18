"""Audio primitives: resampling, energy measurement, and playback buffering.

``audioop`` was removed from the standard library in Python 3.13, so the PCM
helpers here are self-contained. NumPy is used when available (the audio path is
hot - 50 frames/second/call), with a pure-Python fallback so the engine still
runs on a bare interpreter.
"""

from __future__ import annotations

import array
import asyncio
import logging
import math
import time
from typing import Final

from core.providers.base import AudioFormat

logger = logging.getLogger(__name__)

try:  # pragma: no cover - environment dependent
    import numpy as _np

    HAS_NUMPY: Final = True
except ImportError:  # pragma: no cover
    _np = None  # type: ignore[assignment]
    HAS_NUMPY = False

_INT16_MAX: Final = 32_767
_INT16_MIN: Final = -32_768


# --------------------------------------------------------------------------- #
#  Resampling
# --------------------------------------------------------------------------- #


def resample_pcm16(data: bytes, from_rate: int, to_rate: int) -> bytes:
    """Resample signed 16-bit mono PCM by linear interpolation.

    Linear interpolation is not the highest-fidelity method, but the dominant
    conversions here are 8 kHz telephony to 16 kHz for STT and 24 kHz TTS back
    down to 8 kHz - and the telephony codec already band-limits to ~3.4 kHz, so
    a more expensive filter would buy nothing audible.
    """
    if from_rate == to_rate or not data:
        return data

    # Odd-length input would corrupt the final sample; drop the stray byte.
    if len(data) % 2:
        data = data[:-1]
    if not data:
        return b""

    ratio = to_rate / from_rate

    if HAS_NUMPY:
        source = _np.frombuffer(data, dtype=_np.int16)
        out_len = int(len(source) * ratio)
        if out_len <= 0:
            return b""
        positions = _np.linspace(0, len(source) - 1, out_len)
        resampled = _np.interp(positions, _np.arange(len(source)), source.astype(_np.float32))
        return _np.clip(resampled, _INT16_MIN, _INT16_MAX).astype(_np.int16).tobytes()

    source = array.array("h")
    source.frombytes(data)
    out_len = int(len(source) * ratio)
    if out_len <= 0:
        return b""

    out = array.array("h", bytes(out_len * 2))
    step = (len(source) - 1) / max(out_len - 1, 1)
    for i in range(out_len):
        pos = i * step
        left = int(pos)
        right = min(left + 1, len(source) - 1)
        frac = pos - left
        value = int(source[left] * (1 - frac) + source[right] * frac)
        out[i] = max(_INT16_MIN, min(_INT16_MAX, value))
    return out.tobytes()


def convert(data: bytes, source: AudioFormat, target: AudioFormat) -> bytes:
    """Convert between two PCM formats (rate only; mono is assumed throughout)."""
    if source.encoding != "pcm_s16le" or target.encoding != "pcm_s16le":
        raise ValueError(
            f"only pcm_s16le conversion is supported, got {source.encoding} -> {target.encoding}"
        )
    return resample_pcm16(data, source.sample_rate, target.sample_rate)


# --------------------------------------------------------------------------- #
#  Level measurement
# --------------------------------------------------------------------------- #


def rms(data: bytes) -> float:
    """Root-mean-square amplitude, normalised to 0..1."""
    if len(data) < 2:
        return 0.0
    if len(data) % 2:
        data = data[:-1]

    if HAS_NUMPY:
        samples = _np.frombuffer(data, dtype=_np.int16).astype(_np.float32)
        if samples.size == 0:
            return 0.0
        return float(_np.sqrt(_np.mean(samples**2)) / _INT16_MAX)

    samples = array.array("h")
    samples.frombytes(data)
    if not samples:
        return 0.0
    total = sum(float(s) * s for s in samples)
    return math.sqrt(total / len(samples)) / _INT16_MAX


def dbfs(data: bytes) -> float:
    """Level in dBFS. Returns -100.0 for digital silence."""
    level = rms(data)
    return 20 * math.log10(level) if level > 1e-10 else -100.0


def silence(duration_ms: float, fmt: AudioFormat) -> bytes:
    """Generate silent PCM of the given duration."""
    return b"\x00" * (int(fmt.bytes_per_second * duration_ms / 1000) & ~1)


# --------------------------------------------------------------------------- #
#  Playback buffer
# --------------------------------------------------------------------------- #


class PlaybackBuffer:
    """Byte queue between TTS synthesis and the media transport.

    TTS produces audio in bursts; the transport consumes it at exactly real
    time. This sits between them and, critically, supports **instant
    truncation**: on barge-in :meth:`clear` drops everything not yet handed to
    the transport, which is what makes the agent actually stop talking rather
    than finishing its sentence over the caller.

    :attr:`played_ms` tracks how much audio was really delivered, so the engine
    can record what the caller actually heard of an interrupted turn.
    """

    def __init__(self, fmt: AudioFormat) -> None:
        self.fmt = fmt
        self._buffer = bytearray()
        self._played_bytes = 0
        self._closed = False
        self._complete = False
        self._data_available = asyncio.Event()
        #: Monotonic time the last queued audio was handed to the transport -
        #: i.e. when the agent stopped being audible. 0.0 until anything plays.
        self.drained_at = 0.0

    # -- producer side -----------------------------------------------------

    def push(self, data: bytes) -> None:
        if self._closed or not data:
            return
        self._buffer.extend(data)
        self._data_available.set()

    def mark_complete(self) -> None:
        """Signal that no more audio is coming for this utterance."""
        self._complete = True
        self._data_available.set()

    # -- consumer side -----------------------------------------------------

    async def read(self, size: int, *, timeout: float | None = None) -> bytes:
        """Pull up to ``size`` bytes, waiting for data if the buffer is empty.

        Returns ``b""`` once the utterance is complete and drained, or on
        timeout - the transport treats that as "send silence".
        """
        while True:
            if self._buffer:
                chunk = bytes(self._buffer[:size])
                del self._buffer[: len(chunk)]
                self._played_bytes += len(chunk)
                if not self._buffer:
                    self._data_available.clear()
                    self.drained_at = time.monotonic()
                return chunk

            if self._complete or self._closed:
                return b""

            self._data_available.clear()
            try:
                await asyncio.wait_for(self._data_available.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                return b""

    def read_nowait(self, size: int) -> bytes:
        """Non-blocking read - for transports that poll on their own clock."""
        if not self._buffer:
            return b""
        chunk = bytes(self._buffer[:size])
        del self._buffer[: len(chunk)]
        self._played_bytes += len(chunk)
        if not self._buffer:
            self._data_available.clear()
            self.drained_at = time.monotonic()
        return chunk

    # -- control -----------------------------------------------------------

    def clear(self) -> int:
        """Discard undelivered audio. Returns bytes dropped (barge-in path)."""
        dropped = len(self._buffer)
        self._buffer.clear()
        self._data_available.clear()
        return dropped

    def reset(self) -> None:
        """Clear and start a fresh utterance."""
        self.clear()
        self._played_bytes = 0
        self._complete = False
        self._closed = False

    def close(self) -> None:
        self._closed = True
        self._buffer.clear()
        self._data_available.set()

    # -- introspection -----------------------------------------------------

    @property
    def pending_bytes(self) -> int:
        return len(self._buffer)

    @property
    def pending_ms(self) -> float:
        return self.fmt.duration_ms(len(self._buffer))

    @property
    def played_ms(self) -> float:
        """Audio actually handed to the transport, in milliseconds."""
        return self.fmt.duration_ms(self._played_bytes)

    @property
    def is_draining(self) -> bool:
        """True while the agent still has audio to play."""
        return bool(self._buffer) and not self._closed


class FrameSlicer:
    """Reslices an arbitrary byte stream into fixed-size frames.

    Media transports want exact frame sizes (LiveKit: 10 ms; SIP: 20 ms), while
    providers emit whatever chunk size their HTTP layer produced. This absorbs
    the mismatch and keeps the remainder for the next call.
    """

    def __init__(self, frame_bytes: int) -> None:
        if frame_bytes <= 0:
            raise ValueError("frame_bytes must be positive")
        self.frame_bytes = frame_bytes
        self._remainder = bytearray()

    def push(self, data: bytes) -> list[bytes]:
        """Add data and return every complete frame now available."""
        self._remainder.extend(data)
        frames: list[bytes] = []
        while len(self._remainder) >= self.frame_bytes:
            frames.append(bytes(self._remainder[: self.frame_bytes]))
            del self._remainder[: self.frame_bytes]
        return frames

    def flush(self, *, pad: bool = True) -> bytes:
        """Return the trailing partial frame, zero-padded to full size."""
        if not self._remainder:
            return b""
        tail = bytes(self._remainder)
        self._remainder.clear()
        if pad and len(tail) < self.frame_bytes:
            tail += b"\x00" * (self.frame_bytes - len(tail))
        return tail

    def reset(self) -> None:
        self._remainder.clear()
