"""B1 in the background: what it runs and emits."""

from __future__ import annotations

from control_plane.events.types import EventType
from control_plane.jobs.features import Feature
from control_plane.knowledge.ingest import run_embed_job, run_ingest_job
from control_plane.knowledge.service import EMBED_JOB, INGEST_JOB

FEATURE = Feature(
    "B1",
    slow_jobs={INGEST_JOB: run_ingest_job, EMBED_JOB: run_embed_job},
    emits=frozenset({
        EventType.KNOWLEDGE_INGESTED, EventType.KNOWLEDGE_FAILED, EventType.CALLBACK_REQUESTED,
    }),
)
