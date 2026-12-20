"""B4 in the background: which lead to look at again, and when."""

from __future__ import annotations

from collections.abc import Iterable

from control_plane.db.models import Event
from control_plane.events.dispatcher import HandlerJob
from control_plane.events.types import EventType
from control_plane.jobs import ClaimedJob
from control_plane.jobs.features import Feature
from control_plane.leads import followup
from core.utils.clock import system_clock

#: Payload ``{"lead_id"}`` after a call was scored, or ``{"brief_id"}`` after a
#: planned call ended.
EVALUATE_JOB = "followup.evaluate"
#: Payload ``{}``: follow-up was switched off.
STOP_ALL_JOB = "followup.stop_all"

_BRIEF_OVER = {EventType.BRIEF_COMPLETED, EventType.BRIEF_FAILED, EventType.BRIEF_CANCELLED}


def evaluate_lead(event: Event) -> Iterable[HandlerJob]:
    if event.type == EventType.LEAD_SCORED and event.payload.get("call_id"):
        yield HandlerJob("followup", EVALUATE_JOB, {"lead_id": event.subject_id})
    elif event.type in _BRIEF_OVER and event.payload.get("kind") == "recall":
        yield HandlerJob("followup", EVALUATE_JOB, {"brief_id": event.subject_id})


async def run_evaluate(job: ClaimedJob) -> None:
    now = system_clock.now()
    if brief_id := job.payload.get("brief_id"):
        await followup.after_brief(brief_id, now=now)
    else:
        await followup.review_now(job.payload["lead_id"], now=now, fresh=True)


async def run_stop_all(_job: ClaimedJob) -> None:
    await followup.switched_off(now=system_clock.now())


FEATURE = Feature(
    "B4", jobs={EVALUATE_JOB: run_evaluate, STOP_ALL_JOB: run_stop_all}, consumers=(evaluate_lead,)
)
