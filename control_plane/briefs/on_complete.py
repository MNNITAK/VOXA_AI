"""The ``on_complete`` actions of a brief, one job each (ARCHITECTURE §4.5).

A job may run twice, so each action leaves something the second run finds: a row
with a fixed id, an idempotency key, or a value that is simply set again.
"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs import service
from control_plane.briefs.completion import ON_COMPLETE_JOB
from control_plane.briefs.evaluate import load_spec
from control_plane.db.models import CallBrief, Contact, Event, Task, WebhookSubscription
from control_plane.db.session import session_scope
from control_plane.events.dispatcher import queue_delivery
from control_plane.events.outbox import emit
from control_plane.events.types import EventType
from control_plane.jobs import ClaimedJob
from control_plane.leads import followup
from control_plane.tenancy.queries import NotFound, get_scoped
from core.briefs.contract import (
    BriefCreate,
    BriefStatus,
    CreateTask,
    NotifyOwner,
    ScheduleBrief,
    SendWebhook,
    UpdateCrm,
)
from core.config.enums import ContactStage
from core.utils.clock import Clock, system_clock

logger = logging.getLogger(__name__)


async def run_on_complete_job(job: ClaimedJob, *, clock: Clock = system_clock) -> None:
    brief_id, index = job.payload["brief_id"], int(job.payload["index"])
    blocked: str | None = None
    async with session_scope() as session:
        brief = await get_scoped(session, CallBrief, brief_id, for_update=True)
        spec = load_spec(brief) if brief else None
        if brief is None or spec is None or index >= len(spec.on_complete):
            return
        action = spec.on_complete[index]
        uid = str(uuid.uuid5(uuid.NAMESPACE_OID, f"oc:{brief.id}:{index}"))
        if isinstance(action, UpdateCrm):
            blocked = await _update_crm(session, brief, action)
        elif isinstance(action, CreateTask):
            await _create_task(session, brief, action, uid, clock)
        elif isinstance(action, SendWebhook):
            await _send_webhook(session, brief, action, clock)
        elif isinstance(action, NotifyOwner):
            await _notify_owner(session, brief, action, uid, clock)
        elif isinstance(action, ScheduleBrief):
            await _schedule(session, brief, spec, action, index, uid, clock)
    if blocked:
        await followup.consent_changed(blocked, now=clock.now())


async def _update_crm(session: AsyncSession, brief: CallBrief, action: UpdateCrm) -> str | None:
    """The number, if it is not to be called from now on."""
    contact = await get_scoped(session, Contact, brief.contact_id, for_update=True) if brief.contact_id else None
    if contact is None:
        return None
    if action.stage in set(ContactStage):
        contact.move_to(action.stage)
    if action.tags:
        contact.tags = [*(contact.tags or []), *(t for t in action.tags if t not in (contact.tags or []))]
    if action.copy_captured:
        captured = {k: v for k, v in ((brief.result or {}).get("captured") or {}).items() if v is not None}
        contact.fields = {**(contact.fields or {}), **captured}
    return contact.phone_number if action.stage == ContactStage.DO_NOT_CALL else None


async def _create_task(
    session: AsyncSession, brief: CallBrief, action: CreateTask, uid: str, clock: Clock
) -> None:
    if not brief.user_id or await get_scoped(session, Task, uid) is not None:
        return
    due_at = clock.now() + timedelta(seconds=action.due_in_s) if action.due_in_s is not None else None
    session.add(
        Task(
            id=uid,
            workspace_id=brief.workspace_id,
            user_id=brief.user_id,
            title=action.title[:500],
            due_at=due_at,
            source="brief",
            call_id=(brief.result or {}).get("call_id"),
        )
    )
    await session.flush()
    await emit(
        session, EventType.TASK_CREATED, subject_type="task", subject_id=uid,
        payload={
            "task_id": uid, "title": action.title[:500], "brief_id": brief.id,
            "due_at": due_at.isoformat() if due_at else None,
        },
        occurred_at=clock.now(),
    )


async def _send_webhook(session: AsyncSession, brief: CallBrief, action: SendWebhook, clock: Clock) -> None:
    """The brief's final event, to this endpoint, also if it does not subscribe to it."""
    final = EventType.BRIEF_COMPLETED if brief.status == BriefStatus.DONE else EventType.BRIEF_FAILED
    event = (
        await session.execute(
            select(Event)
            .where(Event.subject_type == "brief", Event.subject_id == brief.id, Event.type == final)
            .order_by(Event.id.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    subscription = await get_scoped(session, WebhookSubscription, action.subscription_id)
    if event is None or subscription is None:
        logger.warning("brief %s: its webhook %s is gone", brief.id, action.subscription_id)
        return
    await queue_delivery(session, subscription.id, event, now=clock.now())


async def _notify_owner(
    session: AsyncSession, brief: CallBrief, action: NotifyOwner, uid: str, clock: Clock
) -> None:
    result: dict[str, Any] = brief.result or {}
    succeeded = False if brief.status == BriefStatus.FAILED else result.get("success")
    if (action.only_if == "success" and succeeded is not True) or (
        action.only_if == "failure" and succeeded is not False
    ):
        return
    who = brief.target_name or brief.target_phone
    verdict = {True: "succeeded", False: "did not succeed"}.get(succeeded, "is finished")
    why = result.get("reason") or (brief.failure_reason or "").replace("_", " ").lower()
    parts = [result.get("summary"), f"Reason: {why}." if why else None]
    if captured := result.get("captured"):
        shown = ", ".join(f"{k.replace('_', ' ')}: {v}" for k, v in captured.items() if v not in (None, ""))
        parts.append(shown[:500])
    if result.get("next_action"):
        parts.append(f"Next: {result['next_action']}")
    await _tell(
        session, brief, uid, title=f"The call to {who} {verdict}",
        body="\n".join(p for p in parts if p) or "Open the dashboard for the details.",
        channels=list(action.channels), clock=clock,
    )


async def _tell(
    session: AsyncSession, brief: CallBrief, uid: str, *, title: str, body: str, channels: list[str],
    clock: Clock,
) -> None:
    """One message to the owner per ``uid``, however often the job runs."""
    if (await session.execute(select(Event.id).where(Event.event_uid == uid))).first():
        return
    await emit(
        session, EventType.NOTIFICATION_CREATED, subject_type="brief", subject_id=brief.id,
        payload={"title": title, "body": body, "channels": channels}, occurred_at=clock.now(), event_uid=uid,
    )


async def _schedule(
    session: AsyncSession, brief: CallBrief, spec: BriefCreate, action: ScheduleBrief, index: int,
    uid: str, clock: Clock,
) -> None:
    """Only a new row in ``scheduled``: the dialer and the gate take it from there."""
    run_at = (brief.completed_at or clock.now()) + timedelta(seconds=action.delay_s)
    try:
        follow_up = service.follow_up_spec(
            spec, action.template, parent_id=brief.id, key=f"next:{brief.id}:{index}", run_at=run_at
        )
        async with session.begin_nested():  # refused, it leaves no draft behind
            await service.create(
                session, follow_up, user_id=brief.user_id, created_by=brief.created_by, schedule=True,
                clock=clock, system_key=True,
            )
    except (ValidationError, NotFound, service.Invalid, service.Conflict) as exc:
        # It was fine when the brief was made, so something was changed or deleted
        # since. Trying again would not help; the owner can.
        logger.warning("brief %s: its follow-up was not created: %s", brief.id, type(exc).__name__)
        why = "its details are no longer valid" if isinstance(exc, ValidationError) else str(exc)
        await _tell(
            session, brief, uid, title="A follow-up call was not scheduled",
            body=f"The follow-up of the call to {brief.target_name or brief.target_phone}: {why}.",
            channels=["telegram", "email", "dashboard"], clock=clock,
        )


__all__ = ["ON_COMPLETE_JOB", "run_on_complete_job"]
