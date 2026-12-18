"""VAD telemetry: per-call trace header and compressed frame chunks."""

from __future__ import annotations

from typing import Any

from sqlalchemy import (
    JSON,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column

from control_plane.db.models.base import Base, TimestampMixin, WorkspaceMixin, _uuid


# --------------------------------------------------------------------------- #
#  VAD telemetry
# --------------------------------------------------------------------------- #


class VadSession(Base, TimestampMixin, WorkspaceMixin):
    """One row per call: how the detector was configured, and what it did.

    Split from the chunks deliberately. Rendering the header of the VAD
    debugger - configuration, counts, the issue list - must not require
    inflating every chunk of a twenty-minute call, so the rollup is computed
    once at ingest and read back as a single row.

    ``config`` is the load-bearing column. A threshold comparison read six
    months from now is meaningless without the thresholds that were in force,
    and those change: this records what actually ran, straight off the live
    detector, not what today's sensitivity mapping would produce.
    """

    __tablename__ = "vad_sessions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    call_id: Mapped[str] = mapped_column(
        ForeignKey("calls.id", ondelete="CASCADE"), nullable=False, unique=True, index=True
    )
    agent_id: Mapped[str | None] = mapped_column(String(36), index=True)

    #: Wire format of the chunks, so an old trace stays readable after a codec
    #: change rather than decoding to nonsense.
    format_version: Mapped[int] = mapped_column(Integer, default=1)
    algorithm: Mapped[str] = mapped_column(String(64), default="")
    config_version: Mapped[int] = mapped_column(Integer, default=0)
    #: Full :meth:`EnergyVAD.config_snapshot` output.
    config: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)

    frame_ms: Mapped[float] = mapped_column(Float, default=20.0)
    frame_count: Mapped[int] = mapped_column(Integer, default=0)
    #: Epoch seconds of frame 0, so transcript and engine events - which carry
    #: epoch timestamps - can be placed on the trace's millisecond axis exactly
    #: rather than approximately.
    started_epoch: Mapped[float] = mapped_column(Float, default=0.0)
    #: Chunks the worker had to discard under back-pressure. Non-zero means the
    #: timeline has a hole, and the UI must say so rather than draw a
    #: continuous line through missing data.
    dropped_chunks: Mapped[int] = mapped_column(Integer, default=0)

    #: Rollup metrics, computed at ingest. See services.vad.summarise.
    summary: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    #: Investigation candidates, computed at ingest. Never called bugs.
    issues: Mapped[list[dict[str, Any]]] = mapped_column(JSON, default=list)

    __table_args__ = (Index("ix_vad_sessions_agent", "agent_id"),)


class VadChunk(Base, WorkspaceMixin):
    """A compressed run of frames.

    One row per few seconds of audio rather than one per 20 ms frame: at 50
    frames a second, a row per frame would be 9,000 inserts for a three-minute
    call and would make the table the largest in the database by two orders of
    magnitude. Columnar-plus-zlib measures ~12x smaller than the equivalent
    JSON while staying byte-exact on decode.

    No TimestampMixin: these are immutable, they are written once in bulk, and
    two extra datetimes per row is real overhead at this row count. The parent
    :class:`VadSession` carries the timestamps.
    """

    __tablename__ = "vad_chunks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    call_id: Mapped[str] = mapped_column(
        ForeignKey("calls.id", ondelete="CASCADE"), nullable=False, index=True
    )
    #: Ordering key within the call. Unique with call_id so a retried upload
    #: cannot duplicate a chunk - the worker may resend after a failure.
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    frame_count: Mapped[int] = mapped_column(Integer, nullable=False)
    start_ms: Mapped[float] = mapped_column(Float, nullable=False)
    frame_ms: Mapped[float] = mapped_column(Float, default=20.0)
    codec: Mapped[str] = mapped_column(String(32), default="zlib-columnar-v1")
    payload: Mapped[bytes] = mapped_column(LargeBinary, nullable=False)

    __table_args__ = (
        UniqueConstraint("call_id", "seq", name="uq_vad_chunk_call_seq"),
        Index("ix_vad_chunks_call_start", "call_id", "start_ms"),
    )
