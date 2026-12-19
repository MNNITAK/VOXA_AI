"""B2 in the background: what it runs and emits."""

from __future__ import annotations

from control_plane.builder.quality import SIM_BATCH_JOB, run_quality_check
from control_plane.events.types import EventType
from control_plane.jobs.features import Feature

FEATURE = Feature(
    "B2",
    slow_jobs={SIM_BATCH_JOB: run_quality_check},
    emits=frozenset({EventType.QUALITY_CHECK_COMPLETED}),
)
