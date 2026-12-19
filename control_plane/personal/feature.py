"""P1 in the background: what it runs and emits. Filled in with the feature."""

from __future__ import annotations

from control_plane.jobs.features import Feature

#: Payload ``{"note_id"}``; key ``tenant_key(f"note.embed:{note_id}:{updated_at}")``.
#: Enqueued by whatever writes a note. Runs again are harmless.
NOTE_EMBED_JOB = "note.embed"
#: Payload ``{}``; key ``tenant_key("bootstrap")``. The assistant's sample content (§2.2).
SEED_JOB = "personal.seed"

FEATURE = Feature("P1")
