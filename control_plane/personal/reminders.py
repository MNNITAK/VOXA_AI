"""Reminder and wake-up calls: briefs to the user's own phone (§11.1 P3, P5).

P3 owns this file. A reminder *is* a :class:`~control_plane.db.models.CallBrief`
of kind ``reminder`` or ``wakeup``; there is no second table and no second way to
dial. A wake-up rings again until somebody answers it; a snooze is one more brief.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, Literal
from zoneinfo import ZoneInfo

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs import service as briefs
from control_plane.briefs.evaluate import REMINDER_ANSWER, load_spec
from control_plane.briefs.wording import REMINDER_FACT
from control_plane.db.models import Call, CallBrief, Task, UserPhone, UserProfile, Workspace
from control_plane.personal import tasks, words
from control_plane.tenancy.queries import NotFound, require_scoped
from core.briefs.contract import (
    PERSONAL_KINDS,
    TERMINAL_BRIEF_STATUSES,
    BriefConstraints,
    BriefContext,
    BriefCreate,
    BriefSchedule,
    BriefStatus,
    BriefTarget,
    RetryPolicy,
)
from core.briefs.daily import DAILY_PRESETS
from core.briefs.schedule import next_occurrence
from core.config.settings import get_settings
from core.engine.tools.builtins.snooze import MAX_MINUTES
from core.nlp.heard import heard_minutes
from core.nlp.timeparse import spoken
from core.utils.clock import Clock, system_clock


class ReminderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: Literal["reminder", "wakeup"] = "reminder"
    #: What to say. A wake-up may have none.
    text: str = Field(default="", max_length=1_000)
    run_at: AwareDatetime
    #: RFC 5545, e.g. ``FREQ=DAILY``.
    recurrence: str | None = Field(default=None, max_length=500)
    #: One of the user's verified phones. Their primary one when left out.
    phone_id: str | None = None
    #: The task it is about.
    task_id: str | None = None


class ReminderOut(BaseModel):
    #: The brief's id.
    id: str
    kind: Literal["reminder", "wakeup"]
    text: str
    run_at: datetime | None
    recurrence: str | None
    #: A brief's. ``failed`` also when the phone was picked up but nobody woke up.
    status: str
    phone_label: str
    #: What they said to it on the phone.
    answer: Literal["done", "snoozed"] | None = None


#: Reminders that are still to come, per person.
MAX_UPCOMING = 200
#: How late a confirmed reminder may be made: "in two minutes", answered after three.
_ANSWER_TIME = timedelta(minutes=5)
#: All tries fit into the quarter of an hour after which a wake-up is missed (§5.3).
#: ``no_response``: picked up, but nobody answered the question. ``voicemail`` talks too.
RETRIES = {
    "wakeup": RetryPolicy(
        max=3, backoff_s=[180], only_if=["no_answer", "busy", "unknown", "no_response", "voicemail"]
    ),
    "reminder": RetryPolicy(max=2, backoff_s=[300], only_if=["no_answer", "busy", "unknown"]),
}
MAX_SNOOZES = 3
#: A try books its whole length in the day's budget (§6.7), so a short one leaves room for the others.
MAX_CALL_S = 120
SNOOZE_MINUTES = {"wakeup": 5, "reminder": 10}
_WAKE_WORDS = frozenset(
    "wake wakeup wake-up waking up alarm call jagana jagane uthana uthane जगाना जगाने उठाना उठाने अलार्म".split()
)


async def create(
    session: AsyncSession,
    reminder: ReminderCreate,
    *,
    user_id: str,
    timezone: str | None = None,
    action_id: str | None = None,
    clock: Clock = system_clock,
) -> CallBrief:
    """Schedule it. Raises ``ValueError`` with a sentence to say: no verified phone,
    a time in the past.

    ``action_id``: the confirmation of a call, whose caller heard the absolute
    time and said yes. The same one makes one reminder.
    """
    now = clock.now()
    run_at = reminder.run_at
    if run_at <= now:
        if action_id is None or run_at < now - _ANSWER_TIME:
            raise ValueError("That time has already passed.")
        run_at = now
    if reminder.kind == "reminder" and not reminder.text:
        raise ValueError("Say what to remind you of.")
    task = await tasks.get(session, reminder.task_id, user_id=user_id) if reminder.task_id else None
    phone = await _phone(session, reminder.phone_id, user_id)
    profile = (
        await session.execute(select(UserProfile).where(UserProfile.user_id == user_id).with_for_update())
    ).scalar_one_or_none()
    if profile is None or not profile.personal_agent_id:
        raise ValueError("Your assistant is not set up yet.")
    waiting = select(func.count(CallBrief.id)).where(*_mine(user_id), *_UPCOMING)
    if (await session.execute(waiting)).scalar_one() >= MAX_UPCOMING:
        raise ValueError(f"You have {MAX_UPCOMING} reminders waiting, which is the most. Cancel some first.")

    if reminder.kind == "wakeup":
        objective = "Wake them up. Keep talking until they clearly say that they are awake."
    else:
        objective = "Remind them of what they asked to be reminded of, and check that they heard it."
    spec = BriefCreate(
        kind=reminder.kind,
        target=BriefTarget(phone=phone.e164, name=profile.display_name, language=profile.language),
        objective=objective,
        context=BriefContext(facts={REMINDER_FACT: reminder.text} if reminder.text else {}),
        schedule=BriefSchedule(
            run_at=run_at,
            timezone=timezone or await zone_of(session, profile),
            recurrence=reminder.recurrence,
            retries=RETRIES[reminder.kind],
        ),
        # They asked for it themselves.
        constraints=BriefConstraints(disclose_ai=False, max_duration_s=MAX_CALL_S),
        idempotency_key=f"reminder:{action_id}" if action_id else None,
    )
    try:
        brief, _ = await briefs.create(
            session, spec, user_id=user_id, created_by="tool:personal" if action_id else "user",
            schedule=True, clock=clock,
        )
    except briefs.Conflict as exc:
        raise ValueError(str(exc)) from exc
    if task is not None:
        task.remind_brief_id = brief.id
    return brief


async def zone_of(session: AsyncSession, profile: UserProfile) -> str:
    zone = profile.timezone or (await session.execute(select(Workspace.timezone))).scalar_one_or_none()
    return zone or get_settings().default_timezone


async def own_phone(session: AsyncSession, user_id: str) -> UserPhone:
    """Their main verified phone. ``ValueError`` when there is none."""
    return await _phone(session, None, user_id)


async def _phone(session: AsyncSession, phone_id: str | None, user_id: str) -> UserPhone:
    if phone_id:
        phone = await require_scoped(session, UserPhone, phone_id)
        if phone.user_id != user_id:
            raise NotFound(f"userphone {phone_id} not found")
        if phone.verified_at is None or phone.pending_claim_until is not None:
            raise ValueError("That phone is not verified yet.")
        return phone
    verified = await session.execute(
        select(UserPhone)
        .where(
            UserPhone.user_id == user_id, UserPhone.verified_at.is_not(None),
            UserPhone.pending_claim_until.is_(None),
        )
        .order_by(UserPhone.is_primary.desc(), UserPhone.verified_at)
        .limit(1)
    )
    phone = verified.scalar_one_or_none()
    if phone is None:
        raise ValueError("You have no verified phone yet. Verify one in the assistant settings of the dashboard.")
    return phone


def _mine(user_id: str) -> tuple[Any, ...]:
    """Not the daily calls, which are a setting (``personal.daily``)."""
    other = or_(CallBrief.preset.is_(None), CallBrief.preset.not_in(DAILY_PRESETS))
    return CallBrief.user_id == user_id, CallBrief.kind.in_(PERSONAL_KINDS), other


#: A repeating reminder is listed once, not again for each of its calls.
_UPCOMING = (
    CallBrief.status.not_in((*TERMINAL_BRIEF_STATUSES, BriefStatus.DRAFT)),
    or_(CallBrief.idempotency_key.is_(None), CallBrief.idempotency_key.not_like("occ:%")),
)


async def upcoming(session: AsyncSession, *, user_id: str, clock: Clock = system_clock) -> list[ReminderOut]:
    """Soonest first."""
    rows = await session.execute(select(CallBrief).where(*_mine(user_id), *_UPCOMING).limit(MAX_UPCOMING))
    found = await _shown(session, list(rows.scalars()), user_id, clock.now())
    return sorted(found, key=lambda r: (r.run_at is None, r.run_at, r.id))


async def past(session: AsyncSession, *, user_id: str, limit: int = 100) -> list[ReminderOut]:
    """Latest first."""
    rows = await session.execute(
        select(CallBrief)
        .where(*_mine(user_id), CallBrief.status.in_(TERMINAL_BRIEF_STATUSES))
        .order_by(CallBrief.run_at.desc().nulls_last(), CallBrief.id)
        .limit(limit)
    )
    return await _shown(session, list(rows.scalars()), user_id, None)


async def show(session: AsyncSession, brief: CallBrief, *, clock: Clock = system_clock) -> ReminderOut:
    return (await _shown(session, [brief], brief.user_id, clock.now()))[0]


async def _shown(
    session: AsyncSession, briefs_: list[CallBrief], user_id: str | None, now: datetime | None
) -> list[ReminderOut]:
    phones = await session.execute(select(UserPhone.e164, UserPhone.label).where(UserPhone.user_id == user_id))
    labels = {number: label for number, label in phones}
    answers = await _answers(session, [brief.id for brief in briefs_ if brief.status == BriefStatus.DONE])
    shown = []
    for brief in briefs_:
        run_at = brief.run_at
        if brief.is_series and now is not None and run_at is not None:
            run_at = next_occurrence(brief.recurrence or "", start=run_at, tz=brief.tz or "UTC", after=now)
        facts = (brief.spec.get("context") or {}).get("facts") or {}
        shown.append(
            ReminderOut(
                id=brief.id, kind=brief.kind,
                # One that was made as a brief, not here, has only its objective.
                text=facts.get(REMINDER_FACT, "" if brief.kind == "wakeup" else brief.spec.get("objective", "")),
                run_at=run_at, recurrence=brief.recurrence,
                status="failed" if brief.status == BriefStatus.DONE and brief.failure_reason else brief.status,
                answer=answers.get(brief.id),
                phone_label=labels.get(brief.target_phone) or brief.target_phone,
            )
        )
    return shown


async def _answers(session: AsyncSession, brief_ids: list[str]) -> dict[str, str]:
    if not brief_ids:
        return {}
    calls = await session.execute(
        select(Call.brief_id, Call.call_metadata).where(Call.brief_id.in_(brief_ids)).order_by(Call.created_at)
    )
    return {brief_id: data[REMINDER_ANSWER] for brief_id, data in calls if (data or {}).get(REMINDER_ANSWER)}


def find(which: str, known: list[tuple[str, ReminderOut]]) -> tuple[list[tuple[str, ReminderOut]], bool]:
    """Those of ``known`` that somebody may mean, and whether it is clear which.

    ``known`` pairs each reminder with how it is named aloud, its time included.
    Clear means that exactly one has every word: "call mom" is not "call the bank".
    """
    said = which.casefold().strip()
    if exact := [r for r in known if said in (r[0].casefold(), r[1].text.casefold())]:
        return exact, len(exact) == 1
    wanted = words.keywords(which)
    scored = []
    for name, reminder in known:
        has = set(words.keywords(name)) | (_WAKE_WORDS if reminder.kind == "wakeup" else set())
        scored.append((sum(word in has for word in wanted), (name, reminder)))
    best = max((score for score, _ in scored), default=0)
    likely = [r for score, r in scored if score == best] if best else []
    return likely, len(likely) == 1 and best == len(wanted)


async def cancel(session: AsyncSession, reminder_id: str, *, user_id: str, clock: Clock = system_clock) -> None:
    """Cancel it, and hang up if it is ringing. Commits. ``NotFound`` for any other
    brief, ``ValueError`` when it is already over."""
    brief = await require_scoped(session, CallBrief, reminder_id)
    if brief.user_id != user_id or brief.kind not in PERSONAL_KINDS:
        raise NotFound(f"reminder {reminder_id} not found")
    try:
        await briefs.cancel(session, brief.id, clock=clock)
    except briefs.Conflict as exc:
        raise ValueError("This reminder is already over.") from exc


# -- during the call ----------------------------------------------------------


async def ringing(session: AsyncSession, call_id: str) -> tuple[Call, CallBrief]:
    """The call to oneself in progress and its brief, locked in the order of ``briefs.lifecycle``."""
    call = await require_scoped(session, Call, call_id, for_update=True)
    brief = await require_scoped(session, CallBrief, call.brief_id, for_update=True) if call.brief_id else None
    if brief is None or brief.kind not in PERSONAL_KINDS or brief.requested_purpose != "personal_self":
        raise ValueError("This is not a reminder call.")
    if call.ended_at is not None or brief.status not in (BriefStatus.DIALING, BriefStatus.IN_PROGRESS):
        raise ValueError("This call is over.")
    return call, brief


async def _snoozed(session: AsyncSession, brief: CallBrief) -> tuple[int, str, CallBrief | None]:
    """How often it was put off before this call, the key of the next snooze, and that brief if it exists."""
    # ``snooze:{first brief}:{n}``: each snooze is a new brief, so the key counts them.
    parts = (brief.idempotency_key or "").split(":")
    first, made = (parts[1], int(parts[2])) if parts[0] == "snooze" else (brief.id, 0)
    key = f"snooze:{first}:{made + 1}"
    query = select(CallBrief).where(CallBrief.idempotency_key == key)
    return made, key, (await session.execute(query)).scalar_one_or_none()


async def snooze(
    session: AsyncSession, call_id: str, minutes: int | None = None, *, heard: Sequence[str] | None = None,
    clock: Clock = system_clock,
) -> str:
    """One more call in ``minutes``, as a brief of its own. Its time, to be said.

    ``heard``: what they said last. Their words win over ``minutes``.

    Asked twice in one call, the last time counts. Raises ``ValueError`` with a
    sentence to say.
    """
    call, brief = await ringing(session, call_id)
    spec = load_spec(brief)
    if spec is None:
        raise ValueError("This reminder cannot be read.")
    made, key, earlier = await _snoozed(session, brief)
    if made >= MAX_SNOOZES:
        raise ValueError(f"It has been put off {MAX_SNOOZES} times, which is the most.")
    now = clock.now()
    if heard is not None:
        try:
            said = heard_minutes(minutes, heard, now=now)
        except ValueError:
            raise ValueError('Their time is not clear. Ask only: "In how many minutes?"') from None
        # Without a number from the model, a time far off belongs to something else they said.
        minutes = None if minutes is None and said and said > MAX_MINUTES else said
        if minutes and minutes > MAX_MINUTES:
            raise ValueError(f"It can be put off by {MAX_MINUTES} minutes at most.")
    run_at = now + timedelta(minutes=minutes or SNOOZE_MINUTES[brief.kind])
    try:
        if earlier is not None:
            schedule = {**earlier.spec["schedule"], "run_at": run_at}
            await briefs.update(session, earlier.id, {"schedule": schedule}, version=earlier.version, clock=clock)
        else:
            again = briefs.follow_up_spec(spec, {}, parent_id=brief.id, key=key, run_at=run_at)
            await briefs.create(
                session, again, user_id=brief.user_id, created_by="tool:personal", schedule=True, clock=clock,
                system_key=True,
            )
    except briefs.Conflict as exc:
        raise ValueError("The next call is under way already.") from exc
    call.call_metadata = {**(call.call_metadata or {}), REMINDER_ANSWER: "snoozed"}
    zone = ZoneInfo(brief.tz or get_settings().default_timezone)
    plan = call.call_metadata.get("plan") or {}
    language = ((plan.get("agent_config") or {}).get("language") or {}).get("output_language") or "en"
    return spoken(run_at.astimezone(zone), language=str(language))


async def mark_done(session: AsyncSession, call_id: str, *, clock: Clock = system_clock) -> None:
    """They did it, or are up. Takes back a snooze of this call and finishes the task it is about."""
    call, brief = await ringing(session, call_id)
    *_, again = await _snoozed(session, brief)
    if again is not None and again.status == BriefStatus.SCHEDULED:
        await cancel(session, again.id, user_id=brief.user_id, clock=clock)
    call.call_metadata = {**(call.call_metadata or {}), REMINDER_ANSWER: "done"}
    # The task names the brief that was made for it, not its occurrences and snoozes.
    family = [i for i in (brief.id, brief.parent_brief_id, brief.root_brief_id) if i]
    found = await session.execute(
        select(Task.id).where(
            Task.user_id == brief.user_id, Task.status == "open", Task.remind_brief_id.in_(family)
        )
    )
    for task_id in found.scalars().all():
        await tasks.complete(session, task_id, user_id=brief.user_id, clock=clock)
