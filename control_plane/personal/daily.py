"""The morning briefing and the evening wrap-up (ARCHITECTURE §11.1 P6).

Each is a repeating brief to the user's own phone, so the scheduler and the
compliance gate treat it like a reminder. Its spec holds nothing private. What
there is to tell is gathered during the call, after whoever answered said that
they are the owner, and the model gets it as data.

``user_profile.daily_calls`` is what the user wants; the series follows it.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import UTC, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs import service as briefs
from control_plane.connectors import accounts, audit, executor, policy
from control_plane.connectors.base import ConnectorContext, PolicyMode
from control_plane.db.models import CallBrief, Task, ToolPolicy, UserProfile
from control_plane.db.session import session_scope
from control_plane.jobs import enqueue
from control_plane.personal import reminders
from control_plane.tenancy.scope import require_tenant_scope
from core.briefs.contract import (
    BriefConstraints,
    BriefCreate,
    BriefSchedule,
    BriefStatus,
    BriefTarget,
)
from core.briefs.daily import DAILY_PRESETS, EVENING, MORNING, OWNER_CONFIRMED
from core.briefs.schedule import next_occurrence
from core.config.enums import Principal
from core.nlp.affirm import Answer
from core.nlp.identity import is_me
from core.utils.clock import Clock, system_clock

CHECK_JOB = "daily.check"
#: The scheduler makes a call ten minutes ahead; this looks at it in between.
CHECK_BEFORE = timedelta(minutes=5)
MAX_LISTED = 8
#: Short, and it leaves the day's budget for calls to oneself (§6.7) to the others.
MAX_CALL_S = 180
CALENDAR = "calendar.list_events"
#: How the calendar says that there is nothing. Any other words make the call.
NO_EVENTS = "Nothing is in the calendar then."


class DailyCall(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool = False
    #: Local time of the user's profile.
    at: time
    #: No call on a day with nothing to tell.
    skip_empty: bool = False


class DailyCalls(BaseModel):
    """Both are off until the user asks for them."""

    model_config = ConfigDict(extra="forbid")

    morning: DailyCall = Field(default_factory=lambda: DailyCall(at=time(8)))
    evening: DailyCall = Field(default_factory=lambda: DailyCall(at=time(21)))


_PRESET = {"morning": MORNING, "evening": EVENING}
_OBJECTIVE = {
    MORNING: "Give them their morning briefing: what is on today.",
    EVENING: "Give them their evening wrap-up: what got done today, and what moves to tomorrow.",
}


# -- settings ------------------------------------------------------------------


def settings_of(profile: UserProfile) -> DailyCalls:
    try:
        return DailyCalls.model_validate(profile.daily_calls or {})
    except ValidationError:
        return DailyCalls()


async def _locked(session: AsyncSession, user_id: str) -> UserProfile:
    query = select(UserProfile).where(UserProfile.user_id == user_id).with_for_update()
    profile = (await session.execute(query.execution_options(populate_existing=True))).scalar_one_or_none()
    if profile is None or not profile.personal_agent_id:
        raise ValueError("Your assistant is not set up yet.")
    return profile


async def save(session: AsyncSession, wanted: DailyCalls, *, user_id: str, clock: Clock = system_clock) -> DailyCalls:
    """Store it and bring the calls in line. Commits. ``ValueError``: no verified phone."""
    profile = await _locked(session, user_id)
    before = settings_of(profile)
    profile.daily_calls = wanted.model_dump(mode="json")
    changed = [name for name in _PRESET if getattr(wanted, name) != getattr(before, name)]
    await _follow(session, profile, wanted, changed, clock)
    return wanted


async def refresh(session: AsyncSession, *, user_id: str, clock: Clock = system_clock) -> None:
    """The user's name, zone, language or main phone changed. Without a phone, both go off."""
    try:
        profile = await _locked(session, user_id)
    except ValueError:
        return
    wanted = settings_of(profile)
    on = [name for name in _PRESET if getattr(wanted, name).enabled]
    if not on:
        return
    try:
        await reminders.own_phone(session, user_id)
    except ValueError:
        for name in on:
            getattr(wanted, name).enabled = False
        profile.daily_calls = wanted.model_dump(mode="json")
    await _follow(session, profile, wanted, on, clock)


async def _follow(
    session: AsyncSession, profile: UserProfile, wanted: DailyCalls, names: list[str], clock: Clock
) -> None:
    """One series for each that is on. The new one first: if it cannot be made, the old one stays."""
    stale: list[str] = []
    for name in names:
        call, preset = getattr(wanted, name), _PRESET[name]
        old = await session.execute(
            select(CallBrief.id).where(
                CallBrief.user_id == profile.user_id, CallBrief.preset == preset, CallBrief.is_series,
                CallBrief.status == BriefStatus.SCHEDULED,
            )
        )
        stale += old.scalars().all()
        if not call.enabled:
            stale += await _put_off(session, profile.user_id, preset)
        if call.enabled:
            series = await _create(session, profile, preset, call, clock)
            if call.skip_empty:
                await plan_check(session, series, after=clock.now(), now=clock.now())
    await session.flush()
    for brief_id in stale:
        await briefs.cancel(session, brief_id, clock=clock)


async def _put_off(session: AsyncSession, user_id: str, preset: str) -> list[str]:
    """Calls they asked for with "call me later". Each is a brief of its own, not of the series."""
    found = await session.execute(
        select(CallBrief.id).where(
            CallBrief.user_id == user_id, CallBrief.preset == preset, CallBrief.idempotency_key.like("snooze:%"),
            CallBrief.status.in_((BriefStatus.SCHEDULED, BriefStatus.DIALING)),
        )
    )
    return list(found.scalars())


async def _had_today(session: AsyncSession, user_id: str, preset: str, zone: str, now: datetime) -> bool:
    """Whether today's call reached them, or is ringing."""
    found = await session.execute(
        select(CallBrief.id).where(
            CallBrief.user_id == user_id, CallBrief.preset == preset, CallBrief.idempotency_key.like("occ:%"),
            CallBrief.run_at >= _midnight(zone, now, 0), CallBrief.run_at < _midnight(zone, now, 1),
            CallBrief.status.in_((BriefStatus.DIALING, BriefStatus.IN_PROGRESS, BriefStatus.DONE)),
        ).limit(1)
    )
    return found.first() is not None


async def _create(
    session: AsyncSession, profile: UserProfile, preset: str, call: DailyCall, clock: Clock
) -> CallBrief:
    phone = await reminders.own_phone(session, profile.user_id)
    zone = await reminders.zone_of(session, profile)
    local = clock.now().astimezone(ZoneInfo(zone))
    first = datetime.combine(local.date(), call.at, ZoneInfo(zone))
    if first <= local or await _had_today(session, profile.user_id, preset, zone, clock.now()):
        first = datetime.combine(local.date() + timedelta(days=1), call.at, ZoneInfo(zone))
    spec = BriefCreate(
        kind="reminder",
        preset=preset,
        target=BriefTarget(phone=phone.e164, name=profile.display_name, language=profile.language),
        objective=_OBJECTIVE[preset],
        schedule=BriefSchedule(
            run_at=first.astimezone(UTC), timezone=zone, recurrence="FREQ=DAILY", retries=reminders.RETRIES["reminder"]
        ),
        constraints=BriefConstraints(disclose_ai=False, max_duration_s=MAX_CALL_S),
    )
    brief, _ = await briefs.create(session, spec, user_id=profile.user_id, schedule=True, clock=clock)
    return brief


# -- a day with nothing to tell --------------------------------------------------


async def plan_check(session: AsyncSession, series: CallBrief, *, after: datetime, now: datetime) -> None:
    """Look at the next call shortly before it, once."""
    if not series.recurrence or series.run_at is None:
        return
    at = next_occurrence(series.recurrence, start=series.run_at, tz=series.tz or "UTC", after=after)
    if at is not None:
        await enqueue(
            session, CHECK_JOB, {"series_id": series.id, "at": at.isoformat()},
            key=f"daily:{series.id}:{at.astimezone(UTC).isoformat()}", run_at=max(now, at - CHECK_BEFORE), priority=50,
        )


class NotMadeYet(Exception):
    """The scheduler has not made the call of today. The job runs again."""


async def check(series_id: str, at: datetime, *, clock: Clock = system_clock) -> bool:
    """Cancel the call at ``at`` if there is nothing to tell. Whether it did."""
    now = clock.now()
    async with session_scope() as session:
        series = (
            await session.execute(select(CallBrief).where(CallBrief.id == series_id))
        ).scalar_one_or_none()
        if series is None or series.status != BriefStatus.SCHEDULED or series.preset not in DAILY_PRESETS:
            return False
        await plan_check(session, series, after=max(at, now), now=now)
        query = select(UserProfile).where(UserProfile.user_id == series.user_id)
        profile = (await session.execute(query)).scalar_one_or_none()
        name = next(n for n, preset in _PRESET.items() if preset == series.preset)
        if profile is None or now >= at or not getattr(settings_of(profile), name).skip_empty:
            return False
        user_id, preset, zone = profile.user_id, series.preset, await reminders.zone_of(session, profile)
        if not (await gather(session, user_id=user_id, preset=preset, zone=zone, now=at)).empty:
            return False
        bound = await _calendar(session)
    if bound is not None:
        # Not in a transaction: Google may take seconds. When in doubt, the phone rings.
        ctx = ConnectorContext(
            workspace_id=require_tenant_scope().workspace_id, user_id=bound.account.user_id,
            principal=Principal.USER, account=bound.account, clock=clock,
        )
        result, _ = await executor.run_tool(bound, _day(preset, zone, at), ctx)
        if not result.ok or result.content != NO_EVENTS:
            return False
    async with session_scope() as session:
        query = select(CallBrief).where(
            CallBrief.parent_brief_id == series_id, CallBrief.run_at == at,
            CallBrief.idempotency_key.like(f"occ:{series_id}:%"),
        )
        brief = (await session.execute(query)).scalar_one_or_none()
        if brief is None:
            raise NotMadeYet(series_id)
        if brief.status != BriefStatus.SCHEDULED or brief.attempts_made:
            return False
        brief.failure_reason = "NOTHING_TO_TELL"
        await session.flush()
        await briefs.cancel(session, brief.id, clock=clock)
    return True


# -- what there is to tell ---------------------------------------------------------


@dataclass
class Told:
    """Lists of lines, in the order they are told."""

    sections: list[tuple[str, list[str]]] = field(default_factory=list)
    #: Open tasks without a date: worth a mention, not a call.
    undated: int = 0

    @property
    def empty(self) -> bool:
        return not any(lines for _, lines in self.sections)

    def text(self) -> str:
        said = [
            "\n".join([f"{title}:", *(f"- {line}" for line in lines[:MAX_LISTED]),
                       *([f"- and {len(lines) - MAX_LISTED} more"] if len(lines) > MAX_LISTED else [])])
            for title, lines in self.sections if lines
        ]
        if self.undated:
            said.append(f"Open tasks without a date: {self.undated}")
        return "\n".join(said)


def _midnight(zone: str, now: datetime, days: int) -> datetime:
    local = now.astimezone(ZoneInfo(zone))
    return datetime.combine(local.date() + timedelta(days=days), time(), ZoneInfo(zone)).astimezone(UTC)


def _day(preset: str, zone: str, now: datetime) -> dict[str, str]:
    """The day to look up in the calendar: today, or in the evening tomorrow."""
    ahead = 1 if preset == EVENING else 0
    start, end = (_midnight(zone, now, ahead + n).astimezone(ZoneInfo(zone)) for n in (0, 1))
    return {"start": start.isoformat(), "end": end.isoformat()}


async def gather(session: AsyncSession, *, user_id: str, preset: str, zone: str, now: datetime) -> Told:
    """The user's own tasks and reminders. Reads only theirs."""
    today, tomorrow, after = (_midnight(zone, now, n) for n in (0, 1, 2))

    def clock_time(at: datetime) -> str:
        return f"{at.astimezone(ZoneInfo(zone)):%I:%M %p}".lstrip("0")

    async def tasks(*where: Any) -> list[str]:
        rows = await session.execute(
            select(Task.title).where(Task.user_id == user_id, *where).order_by(Task.due_at, Task.id).limit(50)
        )
        return [" ".join(title.split()) for title in rows.scalars()]

    open_ = Task.status == "open"
    undated = await session.execute(
        select(func.count(Task.id)).where(Task.user_id == user_id, open_, Task.due_at.is_(None))
    )
    told = Told(undated=undated.scalar_one())
    until = after if preset == EVENING else tomorrow
    ringing = [
        f"{clock_time(r.run_at)}: {r.text or 'wake-up call'}"
        for r in await reminders.upcoming(session, user_id=user_id)
        if r.run_at and max(now, tomorrow if preset == EVENING else now) <= r.run_at < until
    ]
    if preset == MORNING:
        told.sections = [
            ("Due today", await tasks(open_, Task.due_at >= today, Task.due_at < tomorrow)),
            ("Still open from before", await tasks(open_, Task.due_at < today)),
            ("Reminder calls today", ringing),
        ]
    else:
        told.sections = [
            ("Done today", await tasks(Task.status == "done", Task.completed_at >= today, Task.completed_at < tomorrow)),
            ("Not done, so it moves to tomorrow", await tasks(open_, Task.due_at < tomorrow)),
            ("Due tomorrow", await tasks(open_, Task.due_at >= tomorrow, Task.due_at < after)),
            ("Reminder calls tomorrow", ringing),
        ]
    return told


async def _calendar(session: AsyncSession) -> accounts.BoundTool | None:
    """The calendar, if it is connected and may be read without a question."""
    bound = accounts.tools_of(await accounts.list_accounts(session)).get(CALENDAR)
    if bound is None:
        return None
    policies = (await session.execute(select(ToolPolicy))).scalars().all()
    return bound if policy.mode_for(bound.tool, bound.connector.id, policies) is PolicyMode.AUTO else None


# -- during the call -----------------------------------------------------------------

_ASK_AGAIN = (
    "Nothing is told yet: it is not clear that this is the owner. Ask once more whether it is them, for a plain "
    "yes or no, then call this again. Do not say anything private."
)
_STRANGER = (
    "This is not the owner. Tell them nothing private, not even that there are tasks or events. Say that you will "
    "reach the owner another time, say goodbye and end the call."
)
_HOW = {
    MORNING: "Tell them this as their morning briefing.",
    EVENING: "Tell them this as their evening wrap-up: first what got done, then what moves to tomorrow.",
}


async def tell(
    session: AsyncSession, call_id: str, call_token: str | None, reply: str, *, clock: Clock = system_clock
) -> tuple[bool, str]:
    """Judge ``reply``, what the person said to "is that you?". ``(told, text for the model)``."""
    call, brief = await reminders.ringing(session, call_id)
    preset, user_id = brief.preset, brief.user_id
    if preset not in DAILY_PRESETS or not user_id:
        raise ValueError("This is not a daily call.")
    profile = (
        await session.execute(select(UserProfile).where(UserProfile.user_id == user_id))
    ).scalar_one()
    confirmed = (call.call_metadata or {}).get(OWNER_CONFIRMED)
    if confirmed is None:
        answer = is_me(reply, profile.display_name)
        if answer is Answer.UNCLEAR:
            return False, _ASK_AGAIN
        confirmed = answer is Answer.YES
        call.call_metadata = {**(call.call_metadata or {}), OWNER_CONFIRMED: confirmed}
    if not confirmed:
        return False, _STRANGER
    zone, now = await reminders.zone_of(session, profile), clock.now()
    told = await gather(session, user_id=user_id, preset=preset, zone=zone, now=now)
    has_calendar = await _calendar(session) is not None
    text = told.text()
    if text:
        # Others may have written a title, as the caller of a callback does. With this on
        # record, the executor asks before it changes anything in this call (§7.3).
        audit.record(
            session, workspace_id=call.workspace_id, connector_id="voxa_personal", tool_name="daily_briefing",
            tier="read", decision="allowed", reason="owner_confirmed", user_id=user_id, call_id=call.id,
            principal=call.principal,
        )
    # Frees the call's row, which the executor's audit refers to.
    await session.commit()

    parts = []
    if has_calendar:
        # Through the executor, so it is audited and later writes ask first (§7.3).
        events = await executor.execute(call_id, call_token, CALENDAR, _day(preset, zone, now), clock=clock)
        if events.status != "ok":
            parts.append("The calendar could not be read. Say so in a few words.")
        elif NO_EVENTS not in events.content:
            day = "tomorrow" if preset == EVENING else "today"
            parts.append(f"In the calendar {day}:\n{events.content}")
    if text:
        parts.append(executor.wrap_untrusted("tasks and reminders", text))
    if not parts:
        return True, "There is nothing to tell. Say so in one friendly line, then ask if there is anything to add."
    return True, "\n\n".join([
        f"It is the owner. {_HOW[preset]} At most five short sentences in their language, as a person would say it: "
        "no lists, no dates that are today. The most important first. Then ask if there is anything to add.",
        *parts,
    ])
