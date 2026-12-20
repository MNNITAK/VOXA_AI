"""Overnight lists: stored, allowed, stopped, reported (§11.1 P4).

Each item is also a task on the user's list, ticked off when it is done. What an
item may do is one exact action, and the user's yes belongs to the sentence that
described it. Each function runs in the caller's workspace scope and transaction.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from sqlalchemy import and_, not_, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.connectors.base import RiskTier
from control_plane.connectors.deferred import Action, action_hash
from control_plane.db.models import DeferredBatch, DeferredTaskRun, Task, ToolAudit, UserProfile
from control_plane.events import outbox
from control_plane.events.types import EventType
from control_plane.jobs import queue
from control_plane.personal import tasks
from control_plane.personal.overnight.outcomes import Outcome, grouped, language_of, say
from control_plane.personal.overnight.schemas import ListOut, StepOut
from control_plane.personal.schemas import TaskCreate
from control_plane.tenancy.queries import NotFound, require_scoped
from core.config.enums import Speaker
from core.config.settings import get_settings
from core.nlp import affirm
from core.nlp.cards import mask, mask_value
from core.utils.clock import Clock, system_clock

RUN_JOB = "overnight.run"
REPORT_JOB = "overnight.report"
#: Time to change one's mind, and to put the phone down, after a list given in a call.
GRACE = timedelta(minutes=10)
MORNING = time(7, 0)
#: A list given at 6:30 is not due at 7:00.
LEAST = timedelta(hours=2)

#: Why an item is not done, for the page to say in the user's language.
Why = Literal[
    "ask",  # it needs a yes to ``readback``
    "question",  # it needs an answer, which is in the text
    "words_not_found",  # the permission is not in the call's transcript
    "unknown",  # it was started and may have gone through
    "dismissed",  # the user wants no more of it
    "failed", "no_answer", "stopped", "paused", "spending_cap", "over",
]


class Conflict(Exception):
    """With a sentence for the user."""


@dataclass(frozen=True)
class Item:
    task: str
    permission: str | None = None
    action: Action | None = None


def _masked(item: Item) -> Item:
    """No card number or code stays on a list, nor gets into its report."""
    return Item(
        mask(item.task), mask(item.permission) if item.permission else None, _masked_action(item.action)
    )


def _masked_action(action: Action | None) -> Action | None:
    return action and replace(action, args=mask_value(action.args), readback=mask(action.readback))


async def add(
    session: AsyncSession, items: Iterable[Item], *, user_id: str, allowed: bool, call_id: str | None = None,
    batch_id: str | None = None, clock: Clock = system_clock,
) -> DeferredBatch:
    """Store a list. One from a call starts by itself; one from the dashboard is a draft
    until the user has read what it would do. ``allowed``: the user heard every
    ``readback`` and said yes. It counts only for items they gave permission for.
    """
    items, now = [_masked(i) for i in items], clock.now()
    batch = DeferredBatch(
        id=batch_id or str(uuid.uuid4()), user_id=user_id, call_id=call_id, source="call" if call_id else "dashboard",
        status="draft", instructions="\n".join(i.task for i in items),
        authorization_quotes=[i.permission for i in items if i.permission],
    )
    session.add(batch)
    await session.flush()
    for number, item in enumerate(items, 1):
        action = item.action
        may = bool(allowed and item.permission and action and not action.reads)
        session.add(
            DeferredTaskRun(
                batch_id=batch.id, step_no=number, title=item.task[:500], permission=item.permission,
                action={"tool": action.tool, "args": action.args, "reads": action.reads} if action else None,
                readback=action.readback if action else None, allowed_at=now if may else None,
            )
        )
    await session.flush()
    if call_id:
        await _start(session, batch, now + GRACE, clock)
    return batch


async def _start(session: AsyncSession, batch: DeferredBatch, at: datetime, clock: Clock) -> None:
    for step in await steps_of(session, batch.id):
        if step.task_id is None:
            task = await tasks.add(
                session, TaskCreate(title=step.title), user_id=batch.user_id, source=batch.source,
                call_id=batch.call_id,
            )
            step.task_id = task.id
    batch.status, batch.start_at = "pending", at
    batch.report_at = await _morning(session, batch.user_id, clock.now())
    await session.flush()
    await queue.enqueue(session, RUN_JOB, {"batch_id": batch.id}, key=f"{RUN_JOB}:{batch.id}", run_at=at)
    await queue.enqueue(
        session, REPORT_JOB, {"batch_id": batch.id}, key=f"{REPORT_JOB}:{batch.id}", run_at=batch.report_at
    )


async def _morning(session: AsyncSession, user_id: str, now: datetime) -> datetime:
    """When the user's quiet hours end, or 7:00, where they live."""
    profile = (
        await session.execute(select(UserProfile).where(UserProfile.user_id == user_id))
    ).scalar_one_or_none()
    zone = ZoneInfo((profile and profile.timezone) or get_settings().default_timezone)
    wake = (profile and profile.quiet_hours_end) or MORNING
    earliest = (now + LEAST).astimezone(zone)
    day = earliest.date() if earliest.time() <= wake else earliest.date() + timedelta(days=1)
    return datetime.combine(day, wake, zone)


async def get(
    session: AsyncSession, batch_id: str, *, user_id: str, for_update: bool = False
) -> DeferredBatch:
    batch = await require_scoped(session, DeferredBatch, batch_id, for_update=for_update)
    if batch.user_id != user_id:
        raise NotFound(f"list {batch_id} not found")
    return batch


async def require_batch(session: AsyncSession, batch_id: str, *, for_update: bool = False) -> DeferredBatch:
    """For the background work, which has no user."""
    return await require_scoped(session, DeferredBatch, batch_id, for_update=for_update)


async def steps_of(session: AsyncSession, *batch_ids: str) -> list[DeferredTaskRun]:
    query = select(DeferredTaskRun).where(DeferredTaskRun.batch_id.in_(batch_ids))
    return list((await session.execute(query.order_by(DeferredTaskRun.step_no))).scalars())


async def recent(session: AsyncSession, *, user_id: str, limit: int) -> list[ListOut]:
    discarded = and_(DeferredBatch.status == "done", DeferredBatch.start_at.is_(None))
    query = select(DeferredBatch).where(DeferredBatch.user_id == user_id, not_(discarded))
    batches = list(
        (await session.execute(query.order_by(DeferredBatch.created_at.desc()).limit(limit))).scalars()
    )
    steps = await steps_of(session, *(b.id for b in batches)) if batches else []
    return [_view(b, [s for s in steps if s.batch_id == b.id]) for b in batches]


async def view(session: AsyncSession, batch: DeferredBatch) -> ListOut:
    return _view(batch, await steps_of(session, batch.id))


def _view(batch: DeferredBatch, steps: list[DeferredTaskRun]) -> ListOut:
    return ListOut(
        id=batch.id, status=batch.status, source=batch.source, created_at=batch.created_at,
        start_at=batch.start_at, report_at=batch.report_at, report_ready_at=batch.report_ready_at,
        steps=[
            StepOut(
                id=s.id, title=s.title, permission=s.permission, status=s.status, outcome=outcome(s), why=s.error,
                text=(s.result or {}).get("text"), readback=s.readback,
                action_hash=_hash(s) if _askable(batch, s) else None,
                allowed=s.allowed_at is not None, finished_at=s.finished_at,
            )
            for s in steps
        ],
    )


def _hash(step: DeferredTaskRun) -> str:
    return action_hash(step.action["tool"], step.action["args"])


def _askable(batch: DeferredBatch, step: DeferredTaskRun) -> bool:
    """Is there something the user can say yes to?"""
    if not step.action or step.action.get("reads") or step.spent_at is not None:
        return False
    if batch.start_at is None:
        return batch.status == "draft"
    return step.status == "needs_input" or (step.status == "skipped" and step.error != "dismissed")


async def start(
    session: AsyncSession, batch_id: str, allow: Mapping[str, str], *, user_id: str, clock: Clock = system_clock
) -> DeferredBatch:
    """Start a draft. ``allow``: item id -> the hash of the action the user said yes to."""
    batch = await get(session, batch_id, user_id=user_id, for_update=True)
    if batch.status != "draft":
        raise Conflict("This list has been started already.")
    steps = {s.id: s for s in await steps_of(session, batch.id)}
    for step_id, seen in allow.items():
        step = steps.get(step_id)
        if step is None or not _askable(batch, step) or _hash(step) != seen:
            raise Conflict("The list has changed. Read it again.")
        step.allowed_at, step.permission = clock.now(), step.title
    batch.authorization_quotes = [s.permission for s in steps.values() if s.permission]
    await _start(session, batch, clock.now(), clock)
    return batch


async def stop(session: AsyncSession, batch_id: str, *, user_id: str, clock: Clock = system_clock) -> DeferredBatch:
    """Nothing more is begun after this commits. What runs at this moment ends."""
    batch = await get(session, batch_id, user_id=user_id, for_update=True)
    if batch.status not in ("draft", "pending", "running"):
        raise Conflict("This list is over already.")
    batch.stop_requested_at = clock.now()
    if batch.status != "running":
        for step in await steps_of(session, batch.id):
            step.status, step.error, step.finished_at = "skipped", "stopped", clock.now()
        batch.status = "done"
    await session.flush()
    return batch


async def _step(session: AsyncSession, step_id: str, user_id: str) -> tuple[DeferredBatch, DeferredTaskRun]:
    found = await require_scoped(session, DeferredTaskRun, step_id)
    batch = await get(session, found.batch_id, user_id=user_id, for_update=True)
    return batch, await require_scoped(session, DeferredTaskRun, step_id, for_update=True)


async def allow(
    session: AsyncSession, step_id: str, seen: str, *, user_id: str, clock: Clock = system_clock
) -> DeferredBatch:
    """The user read what a held item would do and said yes: it runs now."""
    batch, step = await _step(session, step_id, user_id)
    if batch.status == "draft" or not _askable(batch, step) or _hash(step) != seen:
        raise Conflict("There is nothing to allow here any more. Read the list again.")
    if batch.stop_requested_at is not None and batch.status != "done":
        raise Conflict("The list is still stopping. Try again in a moment.")
    now = clock.now()
    step.allowed_at, step.status, step.error, step.result, step.finished_at = now, "pending", None, None, None
    # A list that was stopped or is over goes on for this one item, which the user just asked for.
    batch.stop_requested_at = None
    if batch.status == "done":
        batch.status = "running"
    await session.flush()
    await queue.enqueue(
        session, RUN_JOB, {"batch_id": batch.id}, key=f"{RUN_JOB}:{step.id}:{now.isoformat()}", run_at=now
    )
    return batch


async def dismiss(
    session: AsyncSession, step_id: str, *, user_id: str, clock: Clock = system_clock
) -> DeferredBatch:
    """The user wants no more of a held item. Its task stays on their list."""
    batch, step = await _step(session, step_id, user_id)
    if step.status != "needs_input":
        raise Conflict("This is settled already.")
    step.status, step.error, step.finished_at = "skipped", "dismissed", clock.now()
    await session.flush()
    return batch


# -- what the runner writes ----------------------------------------------------


async def _recorded(session: AsyncSession, step: DeferredTaskRun) -> str | None:
    """What the audit says this item did: the only source of "sent" and "looked up"."""
    query = select(ToolAudit.tier).where(ToolAudit.run_id == step.id, ToolAudit.decision == "executed")
    tiers = set((await session.execute(query)).scalars())
    if step.spent_at is not None and tiers - {RiskTier.READ}:
        return "sent"
    return "looked_up" if RiskTier.READ in tiers else None


def outcome(step: DeferredTaskRun) -> Outcome:
    if step.status in ("pending", "running"):
        return "to_do"
    did = (step.result or {}).get("did")
    if step.status == "done" and did in ("sent", "looked_up"):
        return did
    if step.error == "unknown":
        return "unknown"
    return "waiting" if step.status == "needs_input" and step.action and step.spent_at is None else "not_done"


async def settle(
    session: AsyncSession, step_id: str, status: str, *, why: Why | None = None, text: str | None = None,
    action: Action | None = None, clock: Clock = system_clock,
) -> None:
    """What became of an item. ``done`` stands only with a recorded success.
    ``action``: what the assistant suggests instead, to be allowed.
    """
    text, action = mask(text) if text else None, _masked_action(action)
    step = await require_scoped(session, DeferredTaskRun, step_id, for_update=True)
    did = await _recorded(session, step)
    if why == "unknown" and did == "sent":  # stopped between the provider's answer and this row
        status, why = "done", None
    elif status == "done" and did is None:
        status, why = "needs_input", "question" if text else "no_answer"
    step.status, step.error, step.finished_at = status, why, clock.now()
    step.result = {"text": text.replace("\x00", "")[:4_000] if text else None, "did": did}
    if action is not None:
        step.action = {"tool": action.tool, "args": action.args, "reads": action.reads}
        step.readback, step.allowed_at = action.readback, None
    # Something was looked up for "Email Ravi", but nobody has mailed Ravi: that task stays open.
    if status == "done" and did == "sent" and step.task_id:
        batch = await require_scoped(session, DeferredBatch, step.batch_id)
        task = await session.get(Task, step.task_id)
        if task is not None and task.status == "open":  # the user may have deleted it
            await tasks.complete(session, task.id, user_id=batch.user_id, clock=clock)
    await session.flush()


async def close(session: AsyncSession, batch: DeferredBatch, why: Why, clock: Clock = system_clock) -> None:
    """End the list. What has not been done will not be."""
    for step in await steps_of(session, batch.id):
        if step.status == "running" and step.spent_at is not None:
            await settle(session, step.id, "needs_input", why="unknown", clock=clock)
        elif step.status in ("pending", "running"):
            await settle(session, step.id, "skipped", why=why, clock=clock)
    batch.status = "done"
    await session.flush()


async def report(session: AsyncSession, batch: DeferredBatch, clock: Clock = system_clock) -> None:
    """Tell the user, once."""
    if batch.report_ready_at is not None:
        return
    steps = await steps_of(session, batch.id)
    found = grouped((outcome(step), step.title) for step in steps)
    language = await session.scalar(select(UserProfile.language).where(UserProfile.user_id == batch.user_id))
    batch.report, batch.report_ready_at = found, clock.now()
    await session.flush()
    await outbox.emit(
        session, EventType.DEFERRED_REPORT_READY, subject_type="deferred_batch", subject_id=batch.id,
        # The user's own words only. What was found stays on the page.
        payload={"batch_id": batch.id, "language": language_of(language), **found},
    )


async def latest(session: AsyncSession, *, user_id: str, language: str) -> str | None:
    """The newest list as the notice puts it, for the assistant to say. None without one."""
    query = select(DeferredBatch).where(DeferredBatch.user_id == user_id, DeferredBatch.start_at.is_not(None))
    batch = (await session.execute(query.order_by(DeferredBatch.start_at.desc()).limit(1))).scalar_one_or_none()
    if batch is None:
        return None
    return say(grouped((outcome(s), s.title) for s in await steps_of(session, batch.id)), language)


def was_said(quote: str, transcript: list[dict[str, Any]]) -> bool:
    """Are these the caller's words? Speech and model spell a little differently
    and may use different scripts, so most of them have to be there, close together."""
    wanted = affirm.sounds(quote)
    turns = [affirm.sounds(str(t.get("text") or "")) for t in transcript if t.get("speaker") == Speaker.USER]
    if not wanted:
        return False
    for first in range(len(turns)):
        near = {word for turn in turns[first : first + 3] for word in turn}
        if sum(word in near for word in wanted) >= 0.75 * len(wanted):
            return True
    return False
