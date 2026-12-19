"""The background jobs: reading a source into passages, and embedding those (§11.2 B1).

Both run one at a time, apart from the work of calls, and may run again after a
crash. They are in the job's workspace scope.
"""

from __future__ import annotations

import hashlib
import logging

from sqlalchemy import delete, insert, select, update
from sqlalchemy.orm import undefer

from control_plane.db.models import KnowledgeChunk, KnowledgeSource
from control_plane.db.session import session_scope
from control_plane.events.outbox import emit
from control_plane.events.types import EventType
from control_plane.jobs.queue import ClaimedJob
from control_plane.knowledge import extract, fetch, service
from control_plane.knowledge.embedder import EmbedderUnavailable, get_embedder
from control_plane.tenancy.queries import get_scoped
from core.config.enums import KnowledgeStatus
from core.config.settings import get_settings
from core.utils.clock import system_clock
from core.utils.outbound import UnsafeURL

logger = logging.getLogger(__name__)

#: Small, so that the embedder is never busy for long when a caller asks.
EMBED_BATCH = 8
#: Passages per statement. The event loop, which also places the calls, runs in between.
STORE_BATCH = 100


async def run_ingest_job(job: ClaimedJob) -> None:
    source_id, rev = job.payload["source_id"], job.payload["rev"]
    async with session_scope() as session:
        source = (
            await session.execute(
                select(KnowledgeSource).where(KnowledgeSource.id == source_id).options(undefer(KnowledgeSource.raw))
            )
        ).scalar_one_or_none()
        if source is None or source.rev != rev or source.status == KnowledgeStatus.READY:
            return
        source.status = KnowledgeStatus.PROCESSING
        kind, url, data, content_type = source.kind, source.url, source.raw, source.content_type or ""
        name = source.title
    try:
        if kind == "url":
            page = await fetch.fetch(url, max_bytes=get_settings().knowledge_max_bytes)
            data, content_type, name = page.content, page.content_type, ""
        if data is None:
            raise extract.Unreadable("The file is no longer here. Upload it again.")
        reading = await extract.extract(data, extract.sniff(data, content_type, name))
    except (extract.Unreadable, UnsafeURL) as exc:
        await _failed(source_id, rev, str(exc), keep_file=False)
    except fetch.FetchFailed as exc:
        if exc.again and not job.is_last_attempt:
            raise
        await _failed(source_id, rev, str(exc), keep_file=False)
    except Exception:
        if job.is_last_attempt:
            await _failed(source_id, rev, "Something went wrong on our side. Try again.", keep_file=True)
        raise
    else:
        await _store(source_id, rev, data, reading)


async def _store(source_id: str, rev: int, data: bytes, reading: extract.Reading) -> None:
    pieces = reading.pieces
    digest = hashlib.sha256(data).hexdigest()
    async with session_scope() as session:
        source = await get_scoped(session, KnowledgeSource, source_id, for_update=True)
        if source is None or source.rev != rev:  # deleted or started again meanwhile
            return
        now = system_clock.now()
        source.status, source.error, source.raw, source.ingested_at = KnowledgeStatus.READY, None, None, now
        if source.content_hash == digest and source.chunk_count:
            return
        source.content_hash, source.size_bytes, source.chunk_count = digest, len(data), len(pieces)
        if source.kind == "url" and source.title == (source.url or "")[:255] and reading.title:
            source.title = reading.title
        await session.execute(delete(KnowledgeChunk).where(KnowledgeChunk.source_id == source_id))
        for start in range(0, len(pieces), STORE_BATCH):
            await session.execute(
                insert(KnowledgeChunk),
                [
                    {"workspace_id": source.workspace_id, "source_id": source_id, "agent_id": source.agent_id,
                     "seq": n, "heading": p.heading, "text": p.text}
                    for n, p in enumerate(pieces[start:start + STORE_BATCH], start)
                ],
            )
        await service.ingested(session, source, now)


async def _failed(source_id: str, rev: int, error: str, *, keep_file: bool) -> None:
    async with session_scope() as session:
        source = await get_scoped(session, KnowledgeSource, source_id, for_update=True)
        if source is None or source.rev != rev:
            return
        if not keep_file:
            source.raw = None
        # A page that cannot be read again keeps what was read before.
        stale = source.chunk_count > 0
        source.status = KnowledgeStatus.READY if stale else KnowledgeStatus.FAILED
        source.error = f"{error} Agents still use the copy read earlier." if stale else error
        await emit(
            session, EventType.KNOWLEDGE_FAILED, subject_type="knowledge_source", subject_id=source.id,
            payload={"source_id": source.id, "title": source.title, "error": source.error},
        )


async def run_embed_job(job: ClaimedJob) -> None:
    """Vectors for every passage of the workspace that has none, not only this source's."""
    away = False
    while not away:
        async with session_scope() as session:
            rows = (
                await session.execute(
                    select(KnowledgeChunk.id, KnowledgeChunk.heading, KnowledgeChunk.question, KnowledgeChunk.text)
                    .where(KnowledgeChunk.workspace_id == job.workspace_id, KnowledgeChunk.embedding.is_(None))
                    .order_by(KnowledgeChunk.id).limit(EMBED_BATCH)
                )
            ).all()
        if not rows:
            break
        try:
            vectors = await get_embedder().embed(
                ["\n".join(filter(None, (r.heading, r.question, r.text))) for r in rows], kind="passage"
            )
        except EmbedderUnavailable:
            away = True  # usual where none is installed: passages are found by their words
            continue
        async with session_scope() as session:
            for row, vector in zip(rows, vectors, strict=True):
                await session.execute(
                    update(KnowledgeChunk).where(KnowledgeChunk.id == row.id).values(embedding=vector)
                )
    async with session_scope() as session:
        source = await get_scoped(session, KnowledgeSource, job.payload["source_id"], for_update=True)
        if source is None or source.rev != job.payload["rev"]:
            return
        now = system_clock.now()
        if away:
            await service.embed_later(session, source, tried=job.payload.get("tried", 0), now=now)
        else:
            source.updated_at = now  # ends what the hot cache remembers from before
