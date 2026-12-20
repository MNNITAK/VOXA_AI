"""Scheduled intent calls (ARCHITECTURE §11.2 B6): a list of people, each with their own reason to call.

A list is a ``Campaign`` of kind ``intent_batch`` and every person on it a call
brief. This module only turns a simple form into briefs and reads them back:
timing, retries, cancelling and dialling are those of every other brief.

**Nobody is rung twice for one entry.** A list has an id made from the key its
form was opened with, so a double click finds the first one. An entry is compared
with what the others say now, so the same file imported again finds the first calls,
also after a correction. One that looks like a changed entry is added only if the
user says that it is another call.
"""

from __future__ import annotations

import copy
import hashlib
import json
import uuid
from collections.abc import Collection, Iterable, Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from sqlalchemy import and_, func, or_, select
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs import service
from control_plane.briefs.evaluate import load_spec
from control_plane.briefs.presets import AGREE_PRICE, PRESETS
from control_plane.db.models import Agent, BriefAttempt, Call, CallBrief, Campaign, ComplianceAudit
from control_plane.tenancy.queries import NotFound, require_scoped
from control_plane.tenancy.scope import require_tenant_scope
from core.briefs.contract import BriefCreate, BriefStatus, PriceLimits, TimeWindow
from core.config.enums import CampaignKind
from core.utils.clock import Clock, system_clock
from core.utils.jsonsafe import json_safe
from core.utils.phone import to_e164

PresetId = Literal["bargain", "console", "pickup_ready", "payment_reminder", "survey", "custom"]
Channel = Literal["telegram", "email", "dashboard"]

MAX_ENTRIES = 500
#: An entry without a time means "now", so the same one tomorrow is a new call.
REPEAT_AFTER = timedelta(hours=24)
#: Languages whose spoken prices the limit can be checked in (``core/nlp/numbers.py``).
PRICE_LANGUAGES = ("en", "hi")
#: Asking these again leads to the same answer.
FINAL_REFUSALS = frozenset({"ON_DNC", "DND_REGISTERED", "INVALID_NUMBER", "COUNTRY_NOT_ALLOWED"})

_PRESETS = {preset.id: preset for preset in PRESETS}
_NAMESPACE = uuid.UUID("6f0b1c1e-5a53-4d0c-9c53-9d3a3a0b6b06")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class Price(_Model):
    #: ``buyer``: never pay more than ``limit``. ``seller``: never take less.
    side: Literal["buyer", "seller"]
    target: Decimal = Field(ge=0, lt=10**9)
    limit: Decimal = Field(ge=0, lt=10**9)

    @model_validator(mode="after")
    def _in_order(self) -> Price:
        if self.side == "buyer" and self.limit < self.target:
            raise ValueError("when you buy, the limit cannot be below the price you hope for")
        if self.side == "seller" and self.limit > self.target:
            raise ValueError("when you sell, the limit cannot be above the price you hope for")
        return self


class IntentEntry(_Model):
    """One person to call, and why."""

    phone: str = Field(max_length=40)
    name: str | None = Field(None, max_length=160)
    preset: PresetId = "custom"
    #: What the call is for. Empty: the preset's own words.
    objective: str | None = Field(None, max_length=2000)
    #: What the agent should know, in free text and as single facts.
    details: str | None = Field(None, max_length=4000)
    facts: dict[str, str] = Field(default_factory=dict, max_length=50)
    #: What to find out. Each answer comes back as a value.
    questions: list[str] = Field(default_factory=list, max_length=10)
    #: ``en-IN``, ``hi-IN``… Empty: the agent's own.
    language: str | None = Field(None, max_length=16)
    price: Price | None = None
    #: The agent may close the deal within the limit. Otherwise it notes the offer.
    may_agree: bool = False
    #: What else it may promise.
    may_promise: list[str] = Field(default_factory=list, max_length=20)
    never_say: list[str] = Field(default_factory=list, max_length=50)
    #: Empty: as soon as the list is started.
    run_at: AwareDatetime | None = None
    max_duration_s: int = Field(300, ge=30, le=900)

    @field_validator("phone")
    @classmethod
    def _one_form(cls, value: str) -> str:
        if not (number := to_e164(value)):
            raise ValueError("this is not a phone number; write it with its country code, e.g. +919876543210")
        return number

    @field_validator("questions", "may_promise", "never_say")
    @classmethod
    def _no_blanks(cls, value: list[str]) -> list[str]:
        lines = list(dict.fromkeys(line.strip() for line in value if line.strip()))
        if any(len(line) > 300 for line in lines):
            raise ValueError("each line may have at most 300 characters")
        return lines

    @model_validator(mode="after")
    def _complete(self) -> IntentEntry:
        if self.preset == "custom" and not self.objective:
            raise ValueError("write what the call is for")
        if self.preset == "bargain":
            if self.price is None:
                raise ValueError("a price call needs the price you hope for and your limit")
            if (self.language or "").split("-")[0].lower() not in PRICE_LANGUAGES:
                raise ValueError("price calls work in English and Hindi only; choose one of them")
        elif self.price is not None or self.may_agree:
            raise ValueError("only a price call can have a price limit")
        return self


class BatchSettings(_Model):
    """What every entry of a list shares."""

    timezone: str = Field("Asia/Kolkata", max_length=64)
    #: Hours in which to call, in ``timezone``. The legal calling hours apply as well.
    window: TimeWindow | None = None
    #: More tries if nobody answers or the line is busy.
    retries: int = Field(1, ge=0, le=5)
    notify: list[Channel] = ["dashboard", "telegram", "email"]


class BatchCreate(BatchSettings):
    name: str = Field(min_length=1, max_length=160)
    agent_id: str = Field(max_length=36)
    entries: list[dict[str, Any]] = Field(min_length=1, max_length=MAX_ENTRIES)
    #: Start at once. Otherwise the list waits, and can be edited, until it is started.
    start: bool = False
    #: Made when the form is opened. The same key gives the same list.
    idempotency_key: str = Field(min_length=8, max_length=100)
    #: Entries, by index, that are other calls although they look like one on a list.
    allow_similar: set[int] = Field(default_factory=set, max_length=MAX_ENTRIES)


class EntriesAdd(_Model):
    entries: list[dict[str, Any]] = Field(min_length=1, max_length=MAX_ENTRIES)
    start: bool = False
    #: As in :class:`BatchCreate`.
    allow_similar: set[int] = Field(default_factory=set, max_length=MAX_ENTRIES)


class EntryUpdate(_Model):
    version: int
    entry: IntentEntry


class RowResult(BaseModel):
    #: Counted from 0, in the order they were sent.
    index: int
    #: ``duplicate``: the same entry is on a list already; nothing was added.
    #: ``similar``: nor was this one. It looks like a changed version of ``brief_id``:
    #: change that, or send the row again with its index in ``allow_similar``.
    status: Literal["created", "duplicate", "similar", "rejected"]
    #: Who the ``similar`` one calls.
    like: str | None = None
    brief_id: str | None = None
    batch_id: str | None = None
    error: str | None = None


class Counts(BaseModel):
    draft: int = 0
    scheduled: int = 0
    calling: int = 0
    done: int = 0
    failed: int = 0
    cancelled: int = 0


class BatchOut(BaseModel):
    id: str
    name: str
    agent_id: str
    settings: BatchSettings
    created_at: datetime
    counts: Counts


class BatchPage(BaseModel):
    items: list[BatchOut]
    total: int


class BatchResult(BaseModel):
    #: Null: no entry could be used, so there is no list.
    batch: BatchOut | None
    items: list[RowResult]


class Why(BaseModel):
    """Why somebody has not been called (yet)."""

    #: ``put_off``: will be tried at ``retry_at``. ``refused`` and ``failed`` are over.
    kind: Literal["put_off", "waiting", "refused", "failed"]
    codes: list[str]
    retry_at: datetime | None = None


class Value(BaseModel):
    name: str
    #: The question, or what the value means.
    label: str
    value: Any


class EntryResult(BaseModel):
    success: bool | None
    outcome: str
    summary: str
    reason: str
    next_action: str | None
    violations: list[str]
    captured: list[Value]


class EntryOut(BaseModel):
    id: str
    version: int
    status: str
    entry: IntentEntry | None
    phone: str
    name: str | None
    preset: str | None
    run_at: datetime | None
    next_attempt_at: datetime | None
    attempts_made: int
    completed_at: datetime | None
    why: Why | None
    result: EntryResult | None
    call_id: str | None
    #: This entry repeats another one, and the entry that repeats this one.
    repeats: str | None
    repeated_by: str | None


class BatchDetail(BatchOut):
    entries: list[EntryOut]


class Line(BaseModel):
    speaker: str
    text: str


class AttemptLine(BaseModel):
    at: datetime
    status: str
    error: str | None


class EntryDetail(EntryOut):
    transcript: list[Line]
    attempts: list[AttemptLine]


# --------------------------------------------------------------------------- #
#  Entry <-> brief
# --------------------------------------------------------------------------- #


def to_spec(entry: IntentEntry, settings: BatchSettings, *, agent_id: str, campaign_id: str | None) -> BriefCreate:
    preset = _PRESETS[entry.preset]
    body = copy.deepcopy(preset.defaults)
    limits = body.setdefault("constraints", {})
    limits["must_not_say"] = list(dict.fromkeys([*limits.get("must_not_say", ()), *entry.never_say]))
    limits["authority"] = [*([AGREE_PRICE] if entry.may_agree else ()), *entry.may_promise]
    limits["max_duration_s"] = entry.max_duration_s
    if entry.price:
        limits["price"] = PriceLimits(
            side=entry.price.side, target=entry.price.target, walk_away=entry.price.limit
        ).model_dump(mode="json")
    if entry.questions:
        asked = [
            {"name": f"answer_{n}", "type": "string", "description": question}
            for n, question in enumerate(entry.questions, start=1)
        ]
        kept = [] if entry.preset == "survey" else body.get("capture", {}).get("fields", [])
        body["capture"] = {"fields": [*kept, *asked]}
    if entry.objective:
        body["objective"] = entry.objective
    return BriefCreate.model_validate(
        {
            **body,
            "kind": preset.kind,
            "preset": preset.id,
            "target": {"phone": entry.phone, "name": entry.name, "language": entry.language},
            "agent_id": agent_id,
            "context": {"facts": entry.facts, "text": entry.details},
            "schedule": {
                "run_at": entry.run_at, "timezone": settings.timezone, "window": settings.window,
                "retries": {"max": settings.retries},
            },
            "on_complete": [{"type": "notify_owner", "channels": settings.notify}] if settings.notify else [],
            "campaign_id": campaign_id,
        }
    )


def from_brief(brief: CallBrief) -> IntentEntry | None:
    """The form again, for editing. None for a brief that was made elsewhere."""
    spec = load_spec(brief)
    if spec is None or spec.preset not in _PRESETS:
        return None
    defaults = _PRESETS[spec.preset].defaults
    price = spec.constraints.price
    try:
        return IntentEntry(
            phone=spec.target.phone, name=spec.target.name, preset=spec.preset, language=spec.target.language,
            objective=None if spec.objective == defaults.get("objective") else spec.objective,
            details=spec.context.text, facts=spec.context.facts,
            questions=[f.description for f in spec.capture.fields if f.name.startswith("answer_")],
            price=Price(side=price.side, target=price.target, limit=price.walk_away) if price else None,
            may_agree=AGREE_PRICE in spec.constraints.authority,
            may_promise=[a for a in spec.constraints.authority if a != AGREE_PRICE],
            never_say=[
                p for p in spec.constraints.must_not_say
                if p not in defaults.get("constraints", {}).get("must_not_say", ())
            ],
            run_at=spec.schedule.run_at, max_duration_s=spec.constraints.max_duration_s,
        )
    except ValidationError:
        return None


def _fingerprint(entry: IntentEntry) -> str:
    """What makes two rows the same call. A corrected name does not make it another."""
    body = entry.model_dump(mode="json", exclude={"name", "language", "max_duration_s"})
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


# --------------------------------------------------------------------------- #
#  Make and change
# --------------------------------------------------------------------------- #


def first_error(exc: ValidationError) -> str:
    found = exc.errors(include_url=False, include_input=False, include_context=False)[0]
    where = json_safe(".".join(map(str, found["loc"])))
    said = found["msg"].removeprefix("Value error, ")
    return f"{where}: {said}" if where else said


async def create(
    session: AsyncSession, payload: BatchCreate, *, user_id: str | None, clock: Clock = system_clock
) -> tuple[Campaign | None, bool, list[RowResult]]:
    """The list, whether it is new, and what became of each row."""
    workspace_id = require_tenant_scope().workspace_id
    batch_id = str(uuid.uuid5(_NAMESPACE, f"{workspace_id}:{payload.idempotency_key}"))
    await service.lock_keys(session, [f"batch:{batch_id}"])
    known = (await session.execute(select(Campaign).where(Campaign.id == batch_id))).scalar_one_or_none()
    if known is not None:
        return known, False, []
    await require_scoped(session, Agent, payload.agent_id)
    settings = BatchSettings(**payload.model_dump(include=set(BatchSettings.model_fields)))
    batch = Campaign(
        id=batch_id, workspace_id=workspace_id, name=payload.name, agent_id=payload.agent_id,
        kind=CampaignKind.INTENT_BATCH, brief_template=settings.model_dump(mode="json"),
    )
    async with session.begin_nested() as made:
        session.add(batch)
        await session.flush()
        rows = await add(
            session, batch, payload.entries, user_id=user_id, start=payload.start, sure=payload.allow_similar, clock=clock
        )
        if not any(row.status == "created" for row in rows):
            await made.rollback()
            return None, False, rows
    return batch, True, rows


def settings_of(batch: Campaign) -> BatchSettings:
    return BatchSettings.model_validate(batch.brief_template or {})


async def get_batch(session: AsyncSession, batch_id: str, *, lock: bool = False) -> Campaign:
    batch = await require_scoped(session, Campaign, batch_id, for_update=lock)
    if batch.kind != CampaignKind.INTENT_BATCH:
        raise NotFound(f"campaign {batch_id} not found")
    return batch


async def add(
    session: AsyncSession, batch: Campaign, entries: Sequence[dict[str, Any]], *, user_id: str | None, start: bool,
    sure: Collection[int] = (), clock: Clock = system_clock,
) -> list[RowResult]:
    """Each row is added or rejected by itself."""
    settings = settings_of(batch)
    rows: list[RowResult] = []
    valid: dict[int, IntentEntry] = {}
    for index, raw in enumerate(entries):
        try:
            valid[index] = IntentEntry.model_validate(raw)
        except ValidationError as exc:
            rows.append(RowResult(index=index, status="rejected", error=first_error(exc)))
    await _lock_phones(session, [entry.phone for entry in valid.values()])
    added: set[str] = set()
    for index, entry in valid.items():
        rows.append(
            await _add_one(
                session, batch, settings, entry, index, user_id=user_id, start=start, sure=index in sure, added=added,
                clock=clock,
            )
        )
    batch.total_contacts = (batch.total_contacts or 0) + sum(row.status == "created" for row in rows)
    await session.flush()
    return sorted(rows, key=lambda row: row.index)


async def _lock_phones(session: AsyncSession, phones: Iterable[str]) -> None:
    """Two requests never decide about the same person at the same time."""
    await service.lock_keys(session, {f"intent-phone:{phone}" for phone in phones})


async def _alike(
    session: AsyncSession, entry: IntentEntry, *, skip: Iterable[str], now: datetime
) -> tuple[CallBrief | None, CallBrief | None]:
    """``(the same call, one that looks like it)`` among those still to come or recent.

    Compared with what the entries say now, not with what they said when they were
    added. Alike is another call of this kind to the same phone, one of this kind to
    somebody of the same name, and one that was added as this very row."""
    prefix = f"intent:{_fingerprint(entry)}:"
    found = await session.execute(
        select(CallBrief)
        .join(Campaign, Campaign.id == CallBrief.campaign_id)
        .where(
            Campaign.kind == CampaignKind.INTENT_BATCH,
            CallBrief.status != BriefStatus.CANCELLED,
            CallBrief.id.not_in(list(skip)),
            or_(
                CallBrief.target_phone == entry.phone,
                CallBrief.idempotency_key.like(f"{prefix}%"),
                and_(CallBrief.preset == entry.preset, func.lower(CallBrief.target_name) == (entry.name or "").lower()),
            ),
        )
        .order_by(CallBrief.created_at.desc())
        .limit(100)
    )
    alike = None
    for brief in found.scalars():
        current = from_brief(brief)
        same = current is not None and _fingerprint(current) == _fingerprint(entry)
        recent = not BriefStatus(brief.status).is_terminal or brief.created_at > now - REPEAT_AFTER
        if same and (recent or entry.run_at is not None):
            return brief, None
        if alike is None and recent and not same and (
            brief.preset == entry.preset or (brief.idempotency_key or "").startswith(prefix)
        ):
            alike = brief
    return None, alike


async def _add_one(
    session: AsyncSession, batch: Campaign, settings: BatchSettings, entry: IntentEntry, index: int, *,
    user_id: str | None, start: bool, sure: bool, added: set[str], clock: Clock,
) -> RowResult:
    same, _ = await _alike(session, entry, skip=(), now=clock.now())
    if same is not None:
        return RowResult(index=index, status="duplicate", brief_id=same.id, batch_id=same.campaign_id)
    if not sure:
        # One list may well call somebody twice for different reasons.
        _, alike = await _alike(session, entry, skip=added, now=clock.now())
        if alike is not None:
            shown = ", ".join(filter(None, (alike.target_name, alike.target_phone)))
            return RowResult(
                index=index, status="similar", brief_id=alike.id, batch_id=alike.campaign_id, like=shown,
                error=f"looks like a changed version of a call that is on a list already ({shown})",
            )
    prefix = f"intent:{_fingerprint(entry)}:"
    used = await session.execute(select(func.count(CallBrief.id)).where(CallBrief.idempotency_key.like(f"{prefix}%")))
    try:
        spec = to_spec(entry, settings, agent_id=batch.agent_id, campaign_id=batch.id)
        spec.idempotency_key = f"{prefix}{used.scalar_one() + 1}"
        spec.self_demo = await service.is_own_phone(session, user_id, entry.phone)
        async with session.begin_nested():
            brief, _ = await service.create(
                session, spec, user_id=user_id, schedule=start, clock=clock, system_key=True
            )
        added.add(brief.id)
        return RowResult(index=index, status="created", brief_id=brief.id, batch_id=batch.id)
    except ValidationError as exc:
        error = first_error(exc)
    except (service.Invalid, service.Conflict, NotFound) as exc:
        error = str(exc)
    except (DataError, IntegrityError, OverflowError):
        error = "this row could not be stored"
    return RowResult(index=index, status="rejected", error=error)


async def _entry_brief(session: AsyncSession, brief_id: str) -> tuple[CallBrief, Campaign]:
    brief = await require_scoped(session, CallBrief, brief_id)
    if not brief.campaign_id:
        raise NotFound(f"brief {brief_id} not found")
    return brief, await get_batch(session, brief.campaign_id)


async def update(
    session: AsyncSession, brief_id: str, entry: IntentEntry, *, version: int, user_id: str | None,
    clock: Clock = system_clock,
) -> CallBrief:
    """Change an entry before it is called. The scheduler's own rules say until when."""
    brief, batch = await _entry_brief(session, brief_id)
    await _lock_phones(session, [entry.phone])
    same, _ = await _alike(session, entry, skip=[brief_id], now=clock.now())
    if same is not None and not BriefStatus(same.status).is_terminal:
        raise service.Conflict("the same call is on a list already")
    spec = to_spec(entry, settings_of(batch), agent_id=brief.agent_id or batch.agent_id, campaign_id=batch.id)
    spec.self_demo = await service.is_own_phone(session, user_id or brief.user_id, entry.phone)
    changes = {
        name: getattr(spec, name)
        for name in ("preset", "target", "objective", "context", "constraints", "capture", "success_criteria",
                     "schedule", "self_demo")
    }
    before = load_spec(brief)
    if before is not None and entry.run_at == before.schedule.run_at:
        del changes["schedule"]  # its place in the queue stays as it is
    return await service.update(session, brief_id, changes, version=version, clock=clock)


async def _ids(session: AsyncSession, batch_id: str, *statuses: BriefStatus) -> list[str]:
    found = await session.execute(
        select(CallBrief.id)
        .where(CallBrief.campaign_id == batch_id, CallBrief.status.in_(statuses))
        .order_by(CallBrief.created_at, CallBrief.id)
    )
    return list(found.scalars())


async def start(session: AsyncSession, batch_id: str, *, clock: Clock = system_clock) -> list[RowResult]:
    """Hand every draft to the scheduler. A second click finds none."""
    await get_batch(session, batch_id, lock=True)
    rows = []
    for index, brief_id in enumerate(await _ids(session, batch_id, BriefStatus.DRAFT)):
        try:
            async with session.begin_nested():
                await service.schedule(session, brief_id, clock=clock)
            rows.append(RowResult(index=index, status="created", brief_id=brief_id, batch_id=batch_id))
        except (service.Invalid, service.Conflict) as exc:
            rows.append(RowResult(index=index, status="rejected", brief_id=brief_id, batch_id=batch_id, error=str(exc)))
    return rows


async def cancel(session: AsyncSession, batch_id: str, *, clock: Clock = system_clock) -> None:
    """Cancel what is not over yet, and hang up calls in progress. Commits."""
    await get_batch(session, batch_id)
    open_states = [status for status in BriefStatus if not status.is_terminal]
    for brief_id in await _ids(session, batch_id, *open_states):
        try:
            await service.cancel(session, brief_id, clock=clock)
        except service.Conflict:
            continue  # it ended meanwhile


async def rerun_failed(
    session: AsyncSession, batch_id: str, *, user_id: str | None, clock: Clock = system_clock
) -> list[CallBrief]:
    """Call those again who were never reached. Not those who asked for no calls,
    and not those who have been called again already."""
    await get_batch(session, batch_id, lock=True)
    failed = await _ids(session, batch_id, BriefStatus.FAILED)
    briefs = (await session.execute(select(CallBrief).where(CallBrief.id.in_(failed)))).scalars().all()
    repeated = await _repeated(session, failed)
    again = []
    for brief in briefs:
        if brief.id in repeated or brief.failure_reason in FINAL_REFUSALS:
            continue
        made, _ = await service.rerun(session, brief.id, user_id=user_id, clock=clock)
        again.append(made)
    return again


# --------------------------------------------------------------------------- #
#  Read
# --------------------------------------------------------------------------- #


async def _repeated(session: AsyncSession, ids: Iterable[str]) -> dict[str, str]:
    """``{entry: the latest entry that repeats it}``."""
    found = await session.execute(
        select(CallBrief.parent_brief_id, CallBrief.id)
        .where(CallBrief.parent_brief_id.in_(list(ids)), CallBrief.idempotency_key.like("rerun:%"))
        .order_by(CallBrief.created_at)
    )
    return {parent: child for parent, child in found}


_STATE = {"dialing": "calling", "in_progress": "calling"}


async def batches_out(session: AsyncSession, batches: Sequence[Campaign]) -> list[BatchOut]:
    """With the number of entries in each state. One that was repeated counts once."""
    child = select(CallBrief.parent_brief_id).where(
        CallBrief.parent_brief_id.is_not(None), CallBrief.idempotency_key.like("rerun:%")
    )
    found = await session.execute(
        select(CallBrief.campaign_id, CallBrief.status, func.count(CallBrief.id))
        .where(CallBrief.campaign_id.in_([b.id for b in batches]), CallBrief.id.not_in(child))
        .group_by(CallBrief.campaign_id, CallBrief.status)
    )
    counts: dict[str, Counts] = {}
    for batch_id, status, number in found:
        into, state = counts.setdefault(batch_id, Counts()), _STATE.get(status, status)
        setattr(into, state, getattr(into, state) + number)
    return [
        BatchOut(
            id=b.id, name=b.name, agent_id=b.agent_id, settings=settings_of(b), created_at=b.created_at,
            counts=counts.get(b.id, Counts()),
        )
        for b in batches
    ]


async def page(session: AsyncSession, *, limit: int, offset: int) -> BatchPage:
    ours = Campaign.kind == CampaignKind.INTENT_BATCH
    total = (await session.execute(select(func.count(Campaign.id)).where(ours))).scalar_one()
    rows = await session.execute(
        select(Campaign).where(ours).order_by(Campaign.created_at.desc(), Campaign.id).limit(limit).offset(offset)
    )
    return BatchPage(items=await batches_out(session, rows.scalars().all()), total=total)


async def detail(session: AsyncSession, batch_id: str, *, clock: Clock = system_clock) -> BatchDetail:
    batch = await get_batch(session, batch_id)
    briefs = (
        await session.execute(
            select(CallBrief).where(CallBrief.campaign_id == batch_id).order_by(CallBrief.created_at, CallBrief.id)
        )
    ).scalars().all()
    (head,) = await batches_out(session, [batch])
    return BatchDetail(**head.model_dump(), entries=await entries_out(session, briefs, now=clock.now()))


async def entries_out(session: AsyncSession, briefs: Sequence[CallBrief], *, now: datetime) -> list[EntryOut]:
    ids = [b.id for b in briefs]
    repeated = await _repeated(session, ids)
    refused: dict[str, ComplianceAudit] = {}
    if asked := [b.id for b in briefs if b.deferred_since is not None or b.status == BriefStatus.FAILED]:
        audits = await session.execute(
            select(ComplianceAudit)
            .where(ComplianceAudit.brief_id.in_(asked))
            .order_by(ComplianceAudit.occurred_at, ComplianceAudit.id)
        )
        refused = {audit.brief_id: audit for audit in audits.scalars()}
    calls: dict[str, str] = {
        brief_id: call_id
        for brief_id, call_id in await session.execute(
            select(BriefAttempt.brief_id, BriefAttempt.call_id)
            .where(BriefAttempt.brief_id.in_(ids), BriefAttempt.call_id.is_not(None))
            .order_by(BriefAttempt.attempt_no)
        )
    }
    return [
        EntryOut(
            id=b.id, version=b.version, status=b.status, entry=from_brief(b), phone=b.target_phone, name=b.target_name,
            preset=b.preset, run_at=b.run_at, next_attempt_at=b.next_attempt_at, attempts_made=b.attempts_made or 0,
            completed_at=b.completed_at, why=_why(b, refused.get(b.id), now), result=_result(b),
            call_id=(b.result or {}).get("call_id") or calls.get(b.id),
            repeats=b.parent_brief_id if (b.idempotency_key or "").startswith("rerun:") else None,
            repeated_by=repeated.get(b.id),
        )
        for b in briefs
    ]


def _why(brief: CallBrief, audit: ComplianceAudit | None, now: datetime) -> Why | None:
    if brief.status == BriefStatus.FAILED:
        codes = [brief.failure_reason or "FAILED"]
        refused = audit is not None and audit.verdict != "allow" and brief.failure_reason in audit.reason_codes
        if refused:
            codes = list(dict.fromkeys([*codes, *audit.reason_codes]))
        return Why(kind="refused" if refused or codes[0] in FINAL_REFUSALS else "failed", codes=codes)
    if brief.status != BriefStatus.SCHEDULED:
        return None
    if brief.deferred_since is not None:
        # Without a decision of the gate it was the list's own calling hours.
        known = audit is not None and audit.verdict == "defer" and audit.occurred_at >= brief.deferred_since
        return Why(
            kind="put_off", codes=list(audit.reason_codes) if known else ["OUTSIDE_WINDOW"],
            retry_at=brief.next_attempt_at,
        )
    if brief.attempts_made:
        return Why(kind="put_off", codes=["NOT_REACHED"], retry_at=brief.next_attempt_at)
    if brief.next_attempt_at is not None and brief.next_attempt_at <= now:
        return Why(kind="waiting", codes=["NO_FREE_LINE"], retry_at=None)
    return None


def _result(brief: CallBrief) -> EntryResult | None:
    result = brief.result
    if not result:
        return None
    spec = load_spec(brief)
    labels = {f.name: f.description for f in spec.capture.fields} if spec else {}
    return EntryResult(
        success=result.get("success"), outcome=result.get("outcome") or "unknown", summary=result.get("summary") or "",
        reason=result.get("reason") or "", next_action=result.get("next_action"),
        violations=result.get("violations") or [],
        captured=[
            Value(name=name, label=labels.get(name) or name.replace("_", " "), value=value)
            for name, value in (result.get("captured") or {}).items()
            if value not in (None, "")
        ],
    )


async def entry_detail(session: AsyncSession, brief_id: str, *, clock: Clock = system_clock) -> EntryDetail:
    brief, _ = await _entry_brief(session, brief_id)
    (head,) = await entries_out(session, [brief], now=clock.now())
    call = None
    if head.call_id:
        call = (await session.execute(select(Call).where(Call.id == head.call_id))).scalar_one_or_none()
    transcript = [
        Line(speaker=str(line.get("speaker") or ""), text=str(line.get("text") or ""))
        for line in (call.transcript if call else None) or []
        if isinstance(line, dict) and line.get("speaker") in ("agent", "user") and line.get("text")
    ]
    tried = await service.attempts(session, brief_id)
    return EntryDetail(
        **head.model_dump(), transcript=transcript,
        attempts=[
            AttemptLine(at=a.sip_requested_at or a.created_at, status=a.call_status or a.state, error=a.error)
            for a in tried
        ],
    )


__all__ = [
    "BatchCreate",
    "BatchDetail",
    "BatchOut",
    "BatchPage",
    "BatchResult",
    "BatchSettings",
    "EntriesAdd",
    "EntryDetail",
    "EntryOut",
    "EntryUpdate",
    "IntentEntry",
    "RowResult",
    "add",
    "batches_out",
    "cancel",
    "create",
    "detail",
    "entries_out",
    "entry_detail",
    "first_error",
    "get_batch",
    "page",
    "rerun_failed",
    "settings_of",
    "start",
    "to_spec",
    "update",
]
