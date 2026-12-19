"""B3 in the background: scores after calls, and all over after a change of weights."""

from __future__ import annotations

from collections.abc import Iterable

from control_plane.db.models import Call, Event
from control_plane.db.session import session_scope
from control_plane.events.dispatcher import HandlerJob
from control_plane.events.types import EventType
from control_plane.jobs import ClaimedJob
from control_plane.jobs.features import Feature
from control_plane.leads import service
from control_plane.tenancy.queries import get_scoped

#: Payload ``{"call_id"}``. Locks the lead, and does nothing twice for one
#: revision of the call's analysis.
RESCORE_JOB = "lead.rescore"
#: Payload ``{}``: the weights changed. Scores every open lead from its stored signals.
RESCORE_ALL_JOB = "lead.rescore_all"

#: ``call.ended`` for calls that came with their analysis, as simulated ones do.
#: For the others it makes the lead, and ``call.analyzed`` scores it.
_CALLS = {EventType.CALL_ANALYZED, EventType.CALL_NOT_ANSWERED, EventType.CALL_ENDED}


def rescore_after_call(event: Event) -> Iterable[HandlerJob]:
    # An inbound call gets its contact after ``call.ended`` was written, so the
    # number says whether there is somebody.
    if event.type in _CALLS and (event.payload.get("contact_id") or event.payload.get("phone_number")):
        yield HandlerJob("lead", RESCORE_JOB, {"call_id": event.subject_id})


async def run_rescore(job: ClaimedJob) -> None:
    async with session_scope() as session:
        call = await get_scoped(session, Call, job.payload["call_id"])
        if call is not None:
            await service.record_call(session, call)


async def run_rescore_all(_job: ClaimedJob) -> None:
    after: str | None = ""
    while after is not None:
        async with session_scope() as session:
            after = await service.rescore_open(session, after)


FEATURE = Feature(
    "B3",
    jobs={RESCORE_JOB: run_rescore, RESCORE_ALL_JOB: run_rescore_all},
    consumers=(rescore_after_call,),
    emits=frozenset({EventType.LEAD_CREATED, EventType.LEAD_SCORED, EventType.LEAD_UPDATED}),
)
