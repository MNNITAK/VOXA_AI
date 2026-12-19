"""B1 in the background: what it runs and emits. Filled in with the feature."""

from __future__ import annotations

from control_plane.jobs.features import Feature

#: A slow job. Payload ``{"source_id", "rev"}``; key ``tenant_key(f"ingest:{source_id}:{rev}")``.
#: An older ``rev`` than the source's has nothing to do.
INGEST_JOB = "knowledge.ingest"

FEATURE = Feature("B1")
