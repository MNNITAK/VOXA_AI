"""VAD telemetry: per-call trace header and compressed frame chunks

Two tables rather than one row per frame. At 20 ms frames a three-minute call
produces 9,000 observations; a row each would make this the largest table in
the database by two orders of magnitude and turn the debugger into the reason
the database is slow.

``vad_chunks`` therefore stores a few seconds of frames per row as a
zlib-compressed columnar blob - measured ~12x smaller than the equivalent JSON
and byte-exact on decode. ``vad_sessions`` holds one row per call with the
detector configuration that was actually in force and a precomputed rollup, so
opening the debugger's header does not have to inflate anything.

The unique constraint on (call_id, seq) is what makes upload retries safe: a
worker that times out re-sends chunks it already delivered, and duplicating
them would silently corrupt the timeline.

Revision ID: c7a4f2e91b30
Revises: b3d5e1c7a904
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c7a4f2e91b30"
down_revision: Union[str, Sequence[str], None] = "b3d5e1c7a904"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "vad_sessions",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("call_id", sa.String(length=36), nullable=False),
        sa.Column("agent_id", sa.String(length=36), nullable=True),
        sa.Column("workspace_id", sa.String(length=36), nullable=False),
        sa.Column("format_version", sa.Integer(), nullable=True),
        sa.Column("algorithm", sa.String(length=64), nullable=True),
        sa.Column("config_version", sa.Integer(), nullable=True),
        sa.Column("config", sa.JSON(), nullable=True),
        sa.Column("frame_ms", sa.Float(), nullable=True),
        sa.Column("frame_count", sa.Integer(), nullable=True),
        sa.Column("dropped_chunks", sa.Integer(), nullable=True),
        sa.Column("summary", sa.JSON(), nullable=True),
        sa.Column("issues", sa.JSON(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=True),
        sa.ForeignKeyConstraint(["call_id"], ["calls.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("call_id"),
    )
    op.create_index("ix_vad_sessions_call_id", "vad_sessions", ["call_id"])
    op.create_index("ix_vad_sessions_agent", "vad_sessions", ["agent_id"])
    op.create_index("ix_vad_sessions_workspace_id", "vad_sessions", ["workspace_id"])

    op.create_table(
        "vad_chunks",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("call_id", sa.String(length=36), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("frame_count", sa.Integer(), nullable=False),
        sa.Column("start_ms", sa.Float(), nullable=False),
        sa.Column("frame_ms", sa.Float(), nullable=True),
        sa.Column("codec", sa.String(length=32), nullable=True),
        sa.Column("payload", sa.LargeBinary(), nullable=False),
        sa.ForeignKeyConstraint(["call_id"], ["calls.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("call_id", "seq", name="uq_vad_chunk_call_seq"),
    )
    op.create_index("ix_vad_chunks_call_id", "vad_chunks", ["call_id"])
    # Range scans by time are the whole read pattern: "give me 10s to 12s of
    # this call" must not touch chunks outside the window.
    op.create_index("ix_vad_chunks_call_start", "vad_chunks", ["call_id", "start_ms"])


def downgrade() -> None:
    op.drop_index("ix_vad_chunks_call_start", table_name="vad_chunks")
    op.drop_index("ix_vad_chunks_call_id", table_name="vad_chunks")
    op.drop_table("vad_chunks")

    op.drop_index("ix_vad_sessions_workspace_id", table_name="vad_sessions")
    op.drop_index("ix_vad_sessions_agent", table_name="vad_sessions")
    op.drop_index("ix_vad_sessions_call_id", table_name="vad_sessions")
    op.drop_table("vad_sessions")
