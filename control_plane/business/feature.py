"""B5 in the background: the daily summary."""

from __future__ import annotations

from control_plane.business import digest
from control_plane.events.types import EventType
from control_plane.jobs.features import Feature

FEATURE = Feature(
    "B5",
    jobs={digest.PLAN_JOB: digest.run_plan, digest.SEND_JOB: digest.run_send},
    consumers=(digest.plan_after,),
    emits=frozenset({EventType.DIGEST_READY}),
)
