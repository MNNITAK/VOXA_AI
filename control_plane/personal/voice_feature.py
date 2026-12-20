"""P3 and P5 in the background: tells the owner when a reminder call rang late.

A reminder is a brief, which the scheduler runs. One that was not made at all is
``brief.failed``, which :mod:`control_plane.notify.notices` already announces.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from datetime import datetime, timedelta

from sqlalchemy import select

from control_plane.db.models import Event
from control_plane.db.session import session_scope
from control_plane.events.dispatcher import HandlerJob
from control_plane.events.outbox import emit
from control_plane.events.types import EventType
from control_plane.jobs import ClaimedJob
from control_plane.jobs.features import Feature
from control_plane.notify.notices import own_call
from core.briefs.contract import PERSONAL_KINDS

LATE_JOB = "reminder.late"
#: Later than this, somebody who trusted the alarm should know that it was late.
LATE_AFTER = timedelta(minutes=2)


def _late(event: Event) -> Iterable[HandlerJob]:
    p = event.payload or {}
    if event.type != EventType.BRIEF_DIALING or p.get("kind") not in PERSONAL_KINDS or p.get("attempts_made") != 1:
        return
    if p.get("run_at") and (late := event.occurred_at - datetime.fromisoformat(p["run_at"])) > LATE_AFTER:
        payload = {"brief_id": p["brief_id"], "kind": p["kind"], "preset": p.get("preset"), "minutes": int(late.total_seconds() // 60)}
        yield HandlerJob("late", LATE_JOB, payload)


async def tell_late(job: ClaimedJob) -> None:
    p = job.payload
    uid = str(uuid.uuid5(uuid.NAMESPACE_OID, f"late:{p['brief_id']}"))
    what = own_call(p["kind"], p.get("preset"))
    async with session_scope() as session:
        if (await session.execute(select(Event.id).where(Event.event_uid == uid))).first():
            return
        await emit(
            session, EventType.NOTIFICATION_CREATED, subject_type="brief", subject_id=p["brief_id"],
            payload={
                "title": f"Your {what} was late",
                "body": f"It rang {p['minutes']} minutes after its time, because our system was busy or down.",
                "channels": ["telegram", "email", "dashboard"],
            },
            event_uid=uid,
        )


FEATURE = Feature("P3", jobs={LATE_JOB: tell_late}, consumers=(_late,))
