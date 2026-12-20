"""P1 in the background: what it runs and emits."""

from __future__ import annotations

from control_plane.events.types import EventType
from control_plane.jobs import ClaimedJob
from control_plane.jobs.features import Feature
from control_plane.verification import service as verification
from core.utils.clock import system_clock


async def _claims_due(_job: ClaimedJob) -> None:
    await verification.complete_claims(now=system_clock.now())


FEATURE = Feature(
    "P1",
    jobs={verification.CLAIM_JOB: _claims_due},
    emits=frozenset({
        EventType.NOTE_CREATED, EventType.TASK_COMPLETED, EventType.PHONE_VERIFIED,
        EventType.PHONE_CLAIM_REQUESTED,
    }),
)
