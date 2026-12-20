"""Creating and steering Call Briefs (ARCHITECTURE §4). Everything here runs in a tenant scope.

Nothing here dials, or could: a brief that should run is a row with
``status='scheduled'`` and ``next_attempt_at``. The scheduler claims it and asks
the compliance gate.
"""

from __future__ import annotations

import functools
import hashlib
import json
import logging
import re
from collections.abc import Iterable
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, available_timezones

from pydantic import ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs import completion, occurrences
from control_plane.briefs.cancel import cancel_and_hang_up
from control_plane.compliance.gate import own_phones
from control_plane.db.models import (
    Agent,
    BriefAttempt,
    Call,
    CallBrief,
    Campaign,
    Contact,
    UserPhone,
    UserProfile,
    WebhookSubscription,
    Workspace,
)
from control_plane.events.types import EventType
from control_plane.services import calls
from control_plane.tenancy.queries import NotFound, require_scoped, tenant_key
from core.briefs.contract import (
    PERSONAL_KINDS,
    AttemptState,
    BriefCreate,
    BriefEvent,
    BriefStatus,
    CreatedBy,
    CreateTask,
    InvalidTransition,
    ScheduleBrief,
    SendWebhook,
    default_retry_policy,
    derive_purpose,
    next_brief_status,
)
from core.briefs.schedule import next_occurrence
from core.config.settings import get_settings
from core.utils.clock import Clock, system_clock
from core.utils.jsonsafe import json_safe

logger = logging.getLogger(__name__)

#: NOTIFY channel that wakes the scheduler for a brief that is due now (§5.1).
BRIEF_DUE = "brief_due"

#: Keys the platform makes itself (§4.3). A client that could use one could keep
#: a recall or an occurrence from being created.
SYSTEM_KEYS = ("recall:", "snooze:", "occ:", "retry:", "next:", "rerun:", "callme:", "intent:")

#: How far in the past ``run_at`` may be: clocks differ and forms take a while.
LATE_OK = timedelta(minutes=2)
#: How far from now any time of a brief may be.
MAX_AWAY = timedelta(days=5 * 366)
MAX_ACTIONS = 10
#: With those inside the templates of follow-ups. Each takes about a millisecond
#: to check, while the request holds a database connection.
MAX_TOTAL_ACTIONS = 20
MAX_BULK_ACTIONS = 1_000
MAX_CAPTURE_FIELDS = 50
#: The facts go into every prompt of the call.
MAX_FACTS = 50
MAX_FACTS_CHARS = 16_000
MAX_SPEC_CHARS = 64_000
#: A follow-up may plan a follow-up of its own, this many deep.
MAX_FOLLOW_UPS = 3


_TOO_OFTEN = re.compile(r"FREQ=(?:SECONDLY|MINUTELY|HOURLY)|BY(?:SECOND|MINUTE|HOUR)|INTERVAL=0*(?:;|$)", re.I)


class Invalid(ValueError):
    """The request cannot be carried out as written (400). Safe to show."""


class Conflict(Exception):
    """The brief is not in a state that allows this (409). Safe to show."""


# --------------------------------------------------------------------------- #
#  Create
# --------------------------------------------------------------------------- #


def spec_hash(spec: BriefCreate, *, schedule: bool) -> str:
    """Identifies a request, so that a repeat is told apart from a reused key."""
    body = {"spec": spec.model_dump(mode="json", exclude={"idempotency_key"}), "schedule": schedule}
    return hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


async def create(
    session: AsyncSession,
    spec: BriefCreate,
    *,
    user_id: str | None,
    created_by: CreatedBy = "user",
    schedule: bool = False,
    clock: Clock = system_clock,
    system_key: bool = False,
) -> tuple[CallBrief, bool]:
    """The brief, and whether it is new. ``system_key`` allows :data:`SYSTEM_KEYS`."""
    key = spec.idempotency_key
    if key is not None and not system_key and key.startswith(SYSTEM_KEYS):
        raise Invalid(f"an idempotency key may not start with {key.partition(':')[0]}:")
    now = clock.now()
    _check_content(spec)
    digest = spec_hash(spec, schedule=schedule)
    if key is not None:
        # Parallel requests with one key: the second waits, then finds the first's row.
        await _lock_key(session, key)
        existing = (
            await session.execute(select(CallBrief).where(CallBrief.idempotency_key == key))
        ).scalar_one_or_none()
        if existing is not None:
            if existing.spec_hash != digest:
                raise Conflict("this idempotency key was used for a different brief")
            return existing, False

    brief = CallBrief(
        user_id=user_id, created_by=created_by, idempotency_key=key, spec_hash=digest,
        status=BriefStatus.DRAFT, attempts_made=0, version=1, is_series=False,
    )
    await _apply(session, brief, spec, now)
    session.add(brief)
    await session.flush()
    await completion.emit_for(session, EventType.BRIEF_CREATED, brief, now=now)
    if schedule:
        await _schedule(session, brief, now)
    return brief, True


async def _lock_key(session: AsyncSession, key: str) -> None:
    await session.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(tenant_key(f"brief:{key}"), 0)))
    )


async def lock_keys(session: AsyncSession, keys: Iterable[Any]) -> None:
    """Take the locks of many briefs at once, always in the same order.

    Two bulk requests that took them row by row could each wait for the other.
    """
    for key in sorted({k for k in keys if isinstance(k, str) and len(k) <= 255 and json_safe(k) == k}):
        await _lock_key(session, key)


def count_actions(on_complete: Any) -> int:
    """All actions, those inside templates too. Takes unchecked input of any shape."""
    total, waiting = 0, [on_complete]
    while waiting:
        actions = waiting.pop()
        if not isinstance(actions, list):
            continue
        total += len(actions)
        for action in actions:
            template = action.get("template") if isinstance(action, dict) else getattr(action, "template", None)
            if isinstance(template, dict):
                waiting.append(template.get("on_complete"))
    return total


def _check_content(spec: BriefCreate) -> None:
    """Limits of the database and of a prompt, which the contract does not state."""
    if count_actions(spec.on_complete) > MAX_TOTAL_ACTIONS:
        raise Invalid(f"a brief may have at most {MAX_TOTAL_ACTIONS} actions, follow-ups included")
    try:
        body = spec.model_dump(mode="json")
        length = len(json.dumps(body))
    except (ValueError, RecursionError) as exc:
        raise Invalid("the brief cannot be stored") from exc
    if json_safe(body) != body:
        raise Invalid("the brief contains characters or numbers that cannot be stored")
    for name, value, longest in (("preset", spec.preset, 32), ("target.language", spec.target.language, 16)):
        if value and len(value) > longest:
            raise Invalid(f"{name} is longer than {longest} characters")
    if len(spec.on_complete) > MAX_ACTIONS:
        raise Invalid(f"a brief may have at most {MAX_ACTIONS} on_complete actions")
    if len(spec.capture.fields) > MAX_CAPTURE_FIELDS:
        raise Invalid(f"a brief may capture at most {MAX_CAPTURE_FIELDS} fields")
    facts = spec.context.facts
    if len(facts) > MAX_FACTS or sum(len(k) + len(v) for k, v in facts.items()) > MAX_FACTS_CHARS:
        raise Invalid(f"context.facts may hold {MAX_FACTS} facts and {MAX_FACTS_CHARS} characters")
    if length > MAX_SPEC_CHARS:
        raise Invalid("the brief is too long")


@functools.cache
def _timezones() -> frozenset[str]:
    return frozenset(available_timezones())


def _check_delay(name: str, seconds: int | None) -> None:
    if seconds is not None and not 0 <= seconds <= MAX_AWAY.total_seconds():
        raise Invalid(f"{name} must be between 0 and {MAX_AWAY.days} days")


async def _apply(
    session: AsyncSession, brief: CallBrief, spec: BriefCreate, now: datetime, *, depth: int = 0
) -> None:
    """Check ``spec`` against this workspace and copy it onto the row."""
    schedule = spec.schedule
    if schedule.timezone not in _timezones():
        raise Invalid(f"unknown time zone {schedule.timezone!r}")
    if spec.target.timezone and spec.target.timezone not in _timezones():
        raise Invalid(f"unknown time zone {spec.target.timezone!r}")
    for name, at in (("run_at", schedule.run_at), ("expires_at", schedule.expires_at)):
        if at is not None and not now - MAX_AWAY <= at <= now + MAX_AWAY:
            raise Invalid(f"{name} is too far away")
    if schedule.expires_at and schedule.expires_at <= max(now, schedule.run_at or now):
        raise Invalid("expires_at must be after run_at and in the future")
    if any(not 0 < s <= 7 * 86_400 for s in schedule.retries.backoff_s):
        raise Invalid("retry delays must be between 1 second and 7 days")
    if schedule.recurrence:
        _check_recurrence(schedule.recurrence, schedule.run_at or now, schedule.timezone)

    own = await is_own_phone(session, brief.user_id, spec.target.phone)
    agent_id = spec.agent_id
    if agent_id:
        agent = await require_scoped(session, Agent, agent_id)
        if not agent.is_active and not (own and spec.kind == "scheduled_intent" and not schedule.recurrence):
            raise Invalid(
                f"agent '{agent.name}' is switched off, so it can only call your own verified phone. "
                "Activate it to call others."
            )
    elif spec.kind in PERSONAL_KINDS:
        agent_id = (await session.execute(select(UserProfile.personal_agent_id))).scalar_one_or_none()
    if spec.target.contact_id:
        contact = await require_scoped(session, Contact, spec.target.contact_id)
        if contact.phone_number != spec.target.phone:
            raise Invalid("target.phone is not this contact's number")
    if spec.campaign_id:
        await require_scoped(session, Campaign, spec.campaign_id)
    root_id = None
    if spec.parent_brief_id:
        parent = await require_scoped(session, CallBrief, spec.parent_brief_id)
        root_id = parent.root_brief_id or parent.id
    for action in spec.on_complete:
        if isinstance(action, SendWebhook):
            await require_scoped(session, WebhookSubscription, action.subscription_id)
        elif isinstance(action, CreateTask):
            _check_delay("due_in_s", action.due_in_s)
        elif isinstance(action, ScheduleBrief):
            await _check_follow_up(session, brief, spec, action, agent_id, now, depth)
    if spec.constraints.escalation_phone_id:
        phone = await require_scoped(session, UserPhone, spec.constraints.escalation_phone_id)
        if phone.user_id != brief.user_id or not _is_verified(phone):
            raise Invalid("the escalation phone must be a verified phone of yours")

    if spec.self_demo and not own:
        raise Invalid("a self-demo can only call your own verified phone")
    if "retries" not in schedule.model_fields_set:
        retries = default_retry_policy(spec.kind)
        spec = spec.model_copy(update={"schedule": schedule.model_copy(update={"retries": retries})})
        schedule = spec.schedule

    brief.kind, brief.preset, brief.self_demo = spec.kind, spec.preset, spec.self_demo
    brief.requested_purpose = derive_purpose(
        spec.kind, preset=spec.preset, target_is_own_verified_phone=own
    )
    brief.agent_id, brief.contact_id, brief.campaign_id = agent_id, spec.target.contact_id, spec.campaign_id
    brief.parent_brief_id, brief.root_brief_id = spec.parent_brief_id, root_id
    brief.target_phone, brief.target_name = spec.target.phone, (spec.target.name or None)
    if brief.target_name:
        brief.target_name = brief.target_name[:160]
    brief.target_language, brief.target_timezone = spec.target.language, spec.target.timezone
    brief.tz, brief.run_at, brief.expires_at = schedule.timezone, schedule.run_at, schedule.expires_at
    brief.recurrence, brief.is_series = schedule.recurrence, bool(schedule.recurrence)
    brief.retry_max = schedule.retries.max
    brief.spec = spec.model_dump(mode="json")


async def _check_follow_up(
    session: AsyncSession, brief: CallBrief, spec: BriefCreate, action: ScheduleBrief,
    agent_id: str | None, now: datetime, depth: int,
) -> None:
    """Make the follow-up as it will be made after the call, without keeping it.

    Found out only then, a mistake would cost the owner the call.
    """
    if depth >= MAX_FOLLOW_UPS:
        raise Invalid(f"follow-ups may be nested at most {MAX_FOLLOW_UPS} deep")
    _check_delay("delay_s", action.delay_s)
    run_at = max(now, spec.schedule.run_at or now) + timedelta(seconds=action.delay_s)
    try:
        child = follow_up_spec(spec, action.template, parent_id=None, key=None, run_at=run_at)
        _check_content(child)
        shadow = CallBrief(user_id=brief.user_id)
        await _apply(session, shadow, child, run_at, depth=depth + 1)
    except ValidationError as exc:
        first = exc.errors(include_url=False, include_input=False, include_context=False)[0]
        where = ".".join(map(str, first["loc"]))
        raise Invalid(f"the template of schedule_brief: {where}: {first['msg']}") from exc
    except Invalid as exc:
        raise Invalid(f"the template of schedule_brief: {exc}") from exc
    if agent_id and not shadow.agent_id:
        raise Invalid("the template of schedule_brief: choose an agent")


def _check_recurrence(rule: str, start: datetime, timezone: str) -> None:
    """A rule the scheduler can expand. How it does is its own business."""
    if len(rule) > 500 or "\n" in rule or "DTSTART" in rule.upper():
        raise Invalid("recurrence must be a single RRULE without DTSTART; run_at is the start")
    if _TOO_OFTEN.search(rule):
        raise Invalid("a brief may recur at most daily")
    try:
        first = next_occurrence(rule, start=start, tz=timezone)
    except (ValueError, ArithmeticError) as exc:
        raise Invalid(f"recurrence: {exc}") from exc
    if first is None:
        raise Invalid("the recurrence has no occurrence")


def _is_verified(phone: UserPhone) -> bool:
    return phone.verified_at is not None and phone.pending_claim_until is None


async def is_own_phone(session: AsyncSession, user_id: str | None, number: str) -> bool:
    """Whether ``number`` is a verified phone of this user."""
    if user_id is None:
        return False
    phones = await session.execute(
        select(UserPhone).where(UserPhone.user_id == user_id, UserPhone.e164 == number)
    )
    return any(_is_verified(phone) for phone in phones.scalars())


# --------------------------------------------------------------------------- #
#  Change
# --------------------------------------------------------------------------- #


async def _editable(session: AsyncSession, brief_id: str) -> CallBrief:
    return await require_scoped(session, CallBrief, brief_id, for_update=True)


def _advance(brief: CallBrief, event: BriefEvent) -> None:
    try:
        brief.status = next_brief_status(brief.status, event)
    except InvalidTransition as exc:
        raise Conflict(f"the brief is {_words(brief.status)}") from exc


def _words(status: str) -> str:
    return str(status).replace("_", " ")


async def update(
    session: AsyncSession, brief_id: str, changes: dict[str, Any], *, version: int, clock: Clock = system_clock
) -> CallBrief:
    """Replace top-level parts of the spec. Refused once the phone may be ringing."""
    brief = await _editable(session, brief_id)
    if brief.version != version:
        raise Conflict("the brief has changed since you read it; load it again")
    if brief.status not in (BriefStatus.DRAFT, BriefStatus.SCHEDULED):
        raise Conflict(f"the brief is {_words(brief.status)} and can no longer be changed")
    now = clock.now()
    # ``idempotency_key`` and ``spec_hash`` keep describing the request that created it.
    spec = BriefCreate.model_validate({**brief.spec, **changes})
    _check_content(spec)
    was_series, run_at, before = brief.is_series, brief.run_at, occurrences.Before.of(brief)
    if brief.status == BriefStatus.SCHEDULED and was_series != bool(spec.schedule.recurrence):
        raise Conflict("cancel the brief and make a new one to change whether it repeats")
    await _apply(session, brief, spec, now)
    if "schedule" not in changes:
        brief.run_at = run_at  # "now" was turned into a time when it was scheduled
    brief.version += 1
    if brief.status == BriefStatus.SCHEDULED and "schedule" in changes:
        _set_due(brief, now)
    elif brief.status == BriefStatus.SCHEDULED:
        _require_agent(brief)
    if brief.is_series and brief.status == BriefStatus.SCHEDULED:
        await occurrences.revise(session, brief, before, now=now)
    await session.flush()
    return brief


async def schedule(session: AsyncSession, brief_id: str, *, clock: Clock = system_clock) -> CallBrief:
    """``draft`` → ``scheduled``. A brief that is scheduled already stays as it is."""
    brief = await _editable(session, brief_id)
    if brief.status != BriefStatus.SCHEDULED:
        await _schedule(session, brief, clock.now())
    return brief


async def _schedule(session: AsyncSession, brief: CallBrief, now: datetime) -> None:
    _advance(brief, BriefEvent.SCHEDULE)
    _set_due(brief, now)
    await _announce(session, brief, now)


def _require_agent(brief: CallBrief) -> None:
    if not brief.agent_id:
        raise Invalid("choose an agent for this brief")


def _set_due(brief: CallBrief, now: datetime) -> None:
    _require_agent(brief)
    if brief.run_at is not None and brief.run_at < now - LATE_OK and not brief.is_series:
        raise Invalid("run_at is in the past")
    if brief.expires_at is not None and brief.expires_at <= now:
        raise Invalid("expires_at is in the past")
    brief.run_at = brief.run_at or now
    # A series never dials: the scheduler makes an occurrence of it when one is due.
    brief.next_attempt_at = None if brief.is_series else brief.run_at


async def _announce(session: AsyncSession, brief: CallBrief, now: datetime) -> None:
    await session.flush()
    await completion.emit_for(session, EventType.BRIEF_SCHEDULED, brief, now=now)
    await session.execute(select(func.pg_notify(BRIEF_DUE, brief.id)))


async def pause(session: AsyncSession, brief_id: str, *, clock: Clock = system_clock) -> CallBrief:
    """No further attempt until resumed. A call in progress goes on."""
    brief = await _editable(session, brief_id)
    if BriefStatus(brief.status).is_terminal or brief.status == BriefStatus.DRAFT:
        raise Conflict(f"the brief is {_words(brief.status)}")
    brief.paused_at = brief.paused_at or clock.now()
    if brief.is_series:
        await occurrences.stop(session, brief, now=clock.now())
    return brief


async def resume(session: AsyncSession, brief_id: str) -> CallBrief:
    """Its time stays: whether a missed one still runs is the scheduler's rule (§5.3).
    A series goes on with its next time from now."""
    brief = await _editable(session, brief_id)
    if BriefStatus(brief.status).is_terminal:
        raise Conflict(f"the brief is {_words(brief.status)}")
    if brief.is_series and brief.paused_at is not None and brief.status == BriefStatus.SCHEDULED:
        brief.next_attempt_at = None  # the scheduler works it out
    brief.paused_at = None
    await session.flush()
    await session.execute(select(func.pg_notify(BRIEF_DUE, brief.id)))
    return brief


async def run_now(session: AsyncSession, brief_id: str, *, clock: Clock = system_clock) -> CallBrief:
    """Make it due now. A second click finds it under way and changes nothing."""
    brief = await _editable(session, brief_id)
    if brief.status in (BriefStatus.DIALING, BriefStatus.IN_PROGRESS):
        return brief
    if brief.is_series:
        raise Conflict("a repeating brief cannot be run now; its next call comes by itself")
    if brief.status not in (BriefStatus.DRAFT, BriefStatus.SCHEDULED):
        raise Conflict(f"the brief is {_words(brief.status)}; use rerun")
    now = clock.now()
    if brief.status == BriefStatus.DRAFT:
        _advance(brief, BriefEvent.SCHEDULE)
    brief.paused_at = None
    brief.run_at = now
    _set_due(brief, now)
    await _announce(session, brief, now)
    return brief


async def cancel(session: AsyncSession, brief_id: str, *, clock: Clock = system_clock) -> CallBrief:
    """Stop the brief, and its call if there is one (§5.4). Commits. Cancelling
    twice is harmless, and hangs up again if that failed the first time."""
    await cancel_and_hang_up(session, brief_id, now=clock.now())
    brief = await require_scoped(session, CallBrief, brief_id)
    await session.refresh(brief)
    if brief.status != BriefStatus.CANCELLED:
        raise Conflict(f"the brief is {_words(brief.status)}")
    return brief


# --------------------------------------------------------------------------- #
#  Again
# --------------------------------------------------------------------------- #


def follow_up_spec(
    spec: BriefCreate, template: dict[str, Any], *, parent_id: str | None, key: str | None, run_at: datetime | None
) -> BriefCreate:
    """The spec of a child brief: the parent's, with ``template`` merged over it.

    Recurrence and ``on_complete`` are not inherited: a brief that schedules a copy
    of itself would call somebody for ever.
    """
    base = spec.model_dump(mode="json")
    base["on_complete"] = []
    base["schedule"] |= {"recurrence": None, "expires_at": None, "run_at": None}
    merged = _merge(base, template)
    for part in ("target", "schedule"):
        if not isinstance(merged[part], dict):
            raise Invalid(f"{part} must be an object")
    merged["schedule"]["run_at"] = run_at
    if merged["target"].get("phone") != base["target"]["phone"] and "contact_id" not in template["target"]:
        merged["target"]["contact_id"] = None  # somebody else
    merged |= {"idempotency_key": key, "parent_brief_id": parent_id}
    return BriefCreate.model_validate(merged)


def _merge(base: dict[str, Any], over: dict[str, Any]) -> dict[str, Any]:
    return base | {
        k: _merge(base[k], v) if isinstance(v, dict) and isinstance(base.get(k), dict) else v
        for k, v in over.items()
    }


async def rerun(
    session: AsyncSession, brief_id: str, *, user_id: str | None, clock: Clock = system_clock
) -> tuple[CallBrief, bool]:
    """The same call again, as a new brief that is due now.

    While an earlier rerun is not over, that one is returned: a second click must
    not ring somebody twice.
    """
    original = await _editable(session, brief_id)
    if not BriefStatus(original.status).is_terminal:
        raise Conflict(f"the brief is {_words(original.status)} and not over yet")
    prefix = f"rerun:{original.id}:"
    earlier = (
        await session.execute(
            select(CallBrief)
            .where(CallBrief.idempotency_key.like(f"{prefix}%"))
            .order_by(CallBrief.created_at.desc())
        )
    ).scalars().all()
    if earlier and not BriefStatus(earlier[0].status).is_terminal:
        return earlier[0], False
    try:
        spec = BriefCreate.model_validate(original.spec)
    except ValueError as exc:
        raise Conflict("this brief is too old to be repeated; make a new one") from exc
    actions = spec.model_dump(mode="json")["on_complete"]
    again = follow_up_spec(
        spec, {"on_complete": actions}, parent_id=original.id, key=f"{prefix}{len(earlier) + 1}", run_at=None
    )
    return await create(session, again, user_id=user_id, schedule=True, clock=clock, system_key=True)


#: A call-me that could not be placed by then is of no use any more.
CALL_ME_FOR = timedelta(minutes=10)
CALL_ME_S = 600


async def call_me(
    session: AsyncSession, *, user_id: str | None, phone_id: str | None = None, clock: Clock = system_clock
) -> tuple[CallBrief, bool]:
    """The user's own assistant rings them now, on a phone they have verified (§10).

    While one is under way, that one is returned: a second click must not ring twice.
    """
    now = clock.now()
    workspace = (await session.execute(select(Workspace))).scalar_one_or_none()
    phones = await own_phones(session, workspace, now) if workspace and user_id == workspace.owner_user_id else []
    if phone_id:
        phones = [phone for phone in phones if phone.id == phone_id]
        if not phones:
            raise NotFound(f"you have no verified phone {phone_id}")
    if not phones:
        raise Conflict("verify your phone number first; then your assistant can call you")

    profile = (await session.execute(select(UserProfile))).scalar_one_or_none()
    if profile is None or not profile.personal_agent_id:
        raise Conflict("you have no personal assistant; choose one in your settings")

    await _lock_key(session, "callme")
    earlier = (
        await session.execute(
            select(CallBrief).where(CallBrief.idempotency_key.like("callme:%")).order_by(CallBrief.created_at.desc())
        )
    ).scalars().all()
    if earlier and not BriefStatus(earlier[0].status).is_terminal:
        return earlier[0], False
    spec = BriefCreate.model_validate({
        "kind": "scheduled_intent",
        "target": {"phone": phones[0].e164},
        "agent_id": profile.personal_agent_id,
        "objective": "The owner of this account has just asked you to call them. Greet them and help with what they ask.",
        "constraints": {"max_duration_s": CALL_ME_S, "disclose_ai": False},
        "schedule": {
            "timezone": workspace.timezone or get_settings().default_timezone,
            "expires_at": now + CALL_ME_FOR, "retries": {"max": 0},
        },
        "idempotency_key": f"callme:{len(earlier) + 1}",
    })
    return await create(session, spec, user_id=user_id, created_by="user", schedule=True, clock=clock, system_key=True)


# --------------------------------------------------------------------------- #
#  Read
# --------------------------------------------------------------------------- #


async def attempts(session: AsyncSession, brief_id: str) -> Iterable[BriefAttempt]:
    await require_scoped(session, CallBrief, brief_id)
    rows = await session.execute(
        select(BriefAttempt).where(BriefAttempt.brief_id == brief_id).order_by(BriefAttempt.attempt_no)
    )
    return rows.scalars().all()


__all__ = [
    "BRIEF_DUE",
    "Conflict",
    "Invalid",
    "NotFound",
    "attempts",
    "call_me",
    "cancel",
    "create",
    "follow_up_spec",
    "is_own_phone",
    "pause",
    "rerun",
    "resume",
    "run_now",
    "schedule",
    "spec_hash",
    "update",
]
