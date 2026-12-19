"""What business agents may answer from (migration 0018, §11.2 B1)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    Computed,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column

from control_plane.db.models.base import Base, TimestampMixin, Vector, WorkspaceMixin, _uuid
from control_plane.db.models.personal import EMBEDDING_DIM
from core.config.enums import FactSheetStatus, KnowledgeStatus


class KnowledgeSource(Base, TimestampMixin, WorkspaceMixin):
    """A file, web page or FAQ somebody gave us."""

    __tablename__ = "knowledge_sources"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    #: NULL: every agent of the workspace may use it.
    agent_id: Mapped[str | None] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), index=True)
    #: file / url / faq.
    kind: Mapped[str] = mapped_column(String(8), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False)
    url: Mapped[str | None] = mapped_column(Text)
    content_type: Mapped[str | None] = mapped_column(String(128))
    size_bytes: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    #: sha256 of what was read, so that reading it again can stop early.
    content_hash: Mapped[str | None] = mapped_column(String(64))
    #: The upload, for the ingest job, which runs in another process. It is
    #: cleared once read. Loaded only when asked for.
    raw: Mapped[bytes | None] = mapped_column(LargeBinary, deferred=True)

    status: Mapped[str] = mapped_column(
        String(16), default=KnowledgeStatus.PENDING, server_default=KnowledgeStatus.PENDING.value
    )
    #: Goes up with every ingest. A job for an older one has nothing to do.
    rev: Mapped[int] = mapped_column(Integer, default=1, server_default="1")
    chunk_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    #: A sentence of ours for the user.
    error: Mapped[str | None] = mapped_column(Text)
    ingested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (Index("ix_knowledge_sources_list", "workspace_id", "created_at"),)


class KnowledgeChunk(Base, WorkspaceMixin):
    """A passage that fits a prompt. Replaced as a whole when its source is read again."""

    __tablename__ = "knowledge_chunks"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    source_id: Mapped[str] = mapped_column(
        ForeignKey("knowledge_sources.id", ondelete="CASCADE"), nullable=False
    )
    #: Copied from the source: a search filters on it without a join.
    agent_id: Mapped[str | None] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), index=True)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    heading: Mapped[str | None] = mapped_column(String(255))
    #: FAQ only; matched by trigrams before the hybrid search.
    question: Mapped[str | None] = mapped_column(Text)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    tsv: Mapped[Any] = mapped_column(
        TSVECTOR,
        Computed(
            "to_tsvector('simple'::regconfig, "
            "coalesce(heading, '') || ' ' || coalesce(question, '') || ' ' || text)",
            persisted=True,
        ),
    )
    #: NULL until the embedder has seen it; the text search finds it meanwhile.
    embedding: Mapped[list[float] | None] = mapped_column(Vector(EMBEDDING_DIM))

    __table_args__ = (
        UniqueConstraint("source_id", "seq", name="uq_knowledge_chunk_seq"),
        Index("ix_knowledge_chunks_scope", "workspace_id", "agent_id"),
        Index("ix_knowledge_chunks_tsv", "tsv", postgresql_using="gin"),
        Index(
            "ix_knowledge_chunks_question", "question",
            postgresql_using="gin", postgresql_ops={"question": "gin_trgm_ops"},
        ),
        Index(
            "ix_knowledge_chunks_embedding", "embedding",
            postgresql_using="hnsw", postgresql_ops={"embedding": "vector_cosine_ops"},
        ),
    )


class AgentFactSheet(Base, TimestampMixin, WorkspaceMixin):
    """The core facts an agent always has in its prompt. Only an approved one is used."""

    __tablename__ = "agent_fact_sheets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    agent_id: Mapped[str] = mapped_column(ForeignKey("agents.id", ondelete="CASCADE"), nullable=False)
    #: What the model drafted or the owner typed.
    draft: Mapped[str] = mapped_column(Text, default="", server_default="")
    #: What calls use. The owner approved it.
    approved: Mapped[str | None] = mapped_column(Text)
    status: Mapped[str] = mapped_column(
        String(16), default=FactSheetStatus.DRAFT, server_default=FactSheetStatus.DRAFT.value
    )
    #: Where the draft came from: ids of knowledge sources, for display only.
    sources: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    approved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    version: Mapped[int] = mapped_column(Integer, default=1, server_default=text("1"))

    __table_args__ = (
        UniqueConstraint("agent_id", name="uq_fact_sheet_agent"),
    )
