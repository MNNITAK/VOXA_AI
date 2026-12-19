"""B3 in the background: what it runs and emits. Filled in with the feature."""

from __future__ import annotations

from control_plane.jobs.features import Feature

#: Payload ``{"call_id", "analysis_rev"}``; led to by ``call.analyzed`` and
#: ``call.not_answered``. Locks the lead, and does nothing twice for one revision.
RESCORE_JOB = "lead.rescore"
#: Payload ``{}``: the weights changed. Scores every open lead from its stored signals.
RESCORE_ALL_JOB = "lead.rescore_all"

FEATURE = Feature("B3")
