"""B2 in the background: what it runs and emits. Filled in with the feature."""

from __future__ import annotations

from control_plane.jobs.features import Feature

#: A slow job. Payload ``{"run_id"}``; key ``tenant_key(f"sim:{run_id}")``. A restart
#: cancels and repeats it, so it goes on after the last stored result.
SIM_BATCH_JOB = "sim.batch"

FEATURE = Feature("B2")
