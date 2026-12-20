"""Reading the business: today at a glance, and figures of a period (§11.2 B5).

Every query is an aggregate or has a limit, and is meant for 100,000 calls in one
workspace (``bench/business_queries.py``). ``ix_calls_business`` holds all the
columns of a call that are needed here, so the wide rows are not read.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import Date, Integer, and_, case, cast, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.business.schemas import (
    AnalyticsOut,
    Booking,
    Bookings,
    CallCounts,
    DayPoint,
    FollowUp,
    FollowUps,
    HomeOut,
    HotLead,
    HotLeads,
    HourPoint,
    LanguagePoint,
    Missed,
    MissedList,
)
from control_plane.connectors.adapters.voxa_business import TITLE as CALLBACK_TITLE
from control_plane.db.models import Call, CallBrief, Contact, Event, Lead, Task, UserProfile, Workspace
from control_plane.events.types import EventType
from core.briefs.contract import BriefStatus
from core.config.enums import (
    CallDirection,
    CallOutcome,
    CallStatus,
    FollowUpState,
    LeadStage,
    LeadTemperature,
    Principal,
)
from core.config.settings import get_settings

SHOWN = 5
#: A lead is not "missed" on the day of the conversation.
PATIENCE = timedelta(hours=24)
#: How long ago an appointment that is still to come may have been made.
BOOKED_WITHIN = timedelta(days=90)

_PHONE = (CallDirection.INBOUND, CallDirection.OUTBOUND)
_CONVERSED = (CallStatus.COMPLETED, CallStatus.TRANSFERRED)
_UNANSWERED = (CallStatus.NO_ANSWER, CallStatus.BUSY, CallStatus.DECLINED)
_OPEN = (LeadStage.NEW, LeadStage.CONTACTED, LeadStage.QUALIFIED)
_CONVERTED = (LeadStage.BOOKED, LeadStage.WON)


@dataclass(frozen=True)
class Owner:
    zone: ZoneInfo
    personal_agent_id: str | None

    def midnight(self, day: date) -> datetime:
        return datetime.combine(day, time(), self.zone)


async def owner(session: AsyncSession) -> Owner:
    profile = (await session.execute(select(UserProfile))).scalar_one_or_none()
    name = (profile and profile.timezone) or (await session.execute(select(Workspace.timezone))).scalar_one_or_none()
    for wanted in (name, get_settings().default_timezone):
        try:
            return Owner(ZoneInfo(wanted or ""), profile.personal_agent_id if profile else None)
        except (KeyError, ValueError, OSError):
            continue
    return Owner(ZoneInfo("UTC"), profile.personal_agent_id if profile else None)


# --------------------------------------------------------------------------- #
#  Which calls count
# --------------------------------------------------------------------------- #


def _with_customers(who: Owner, *, demo: bool) -> list[Any]:
    demos = select(CallBrief.id).where(CallBrief.self_demo.is_(True))
    where = [Call.direction.in_(_PHONE), Call.redacted.is_(False)]
    if demo:
        return [*where, Call.brief_id.in_(demos)]
    if who.personal_agent_id:
        where.append(or_(Call.agent_id.is_(None), Call.agent_id != who.personal_agent_id))
    return [*where, Call.principal != Principal.USER, or_(Call.brief_id.is_(None), Call.brief_id.not_in(demos))]


#: Somebody spoke with the agent. An answering machine is nobody.
_TALKED = and_(
    or_(Call.status.in_(_CONVERSED), Call.answered_at.is_not(None)), Call.outcome != CallOutcome.VOICEMAIL
)
#: Our own failures and cancelled calls say nothing about how people answer.
_RANG = and_(
    Call.direction == CallDirection.OUTBOUND,
    or_(Call.status.in_((*_CONVERSED, *_UNANSWERED)), Call.answered_at.is_not(None)),
)


def _count(condition: Any) -> Any:
    return func.count(case((condition, 1)))


_COUNTS = (
    func.count(),
    _count(Call.direction == CallDirection.INBOUND),
    _count(Call.direction == CallDirection.OUTBOUND),
    _count(_RANG),
    _count(and_(_RANG, _TALKED)),
)


async def counts(
    session: AsyncSession, who: Owner, start: datetime, end: datetime, *, demo: bool = False
) -> CallCounts:
    row = (
        await session.execute(
            select(*_COUNTS).where(Call.created_at >= start, Call.created_at < end, *_with_customers(who, demo=demo))
        )
    ).one()
    return CallCounts(**dict(zip(CallCounts.model_fields, row, strict=True)))


# --------------------------------------------------------------------------- #
#  Home
# --------------------------------------------------------------------------- #


async def home(session: AsyncSession, *, now: datetime) -> HomeOut:
    who = await owner(session)
    real = await _any(session, who, demo=False)
    demo = not real and await _any(session, who, demo=True)
    today = who.midnight(now.astimezone(who.zone).date())
    return HomeOut(
        started=real or demo,
        demo=demo,
        timezone=who.zone.key,
        today=await counts(session, who, today, now + timedelta(minutes=1), demo=demo),
        hot_leads=await hot_leads(session, demo=demo),
        missed=await missed(session, now, demo=demo),
        followups=await followups(session, now, demo=demo),
        bookings=await bookings(session, today, demo=demo),
    )


async def _any(session: AsyncSession, who: Owner, *, demo: bool) -> bool:
    lead = select(Lead.id).where(Lead.is_demo.is_(demo)).limit(1)
    if (await session.execute(lead)).first():
        return True
    return (await session.execute(select(Call.id).where(*_with_customers(who, demo=demo)).limit(1))).first() is not None


async def hot_leads(session: AsyncSession, *, demo: bool = False) -> HotLeads:
    where = (Lead.is_demo.is_(demo), Lead.stage.in_(_OPEN), Lead.temperature == LeadTemperature.HOT)
    total = (await session.execute(select(func.count()).select_from(Lead).where(*where))).scalar_one()
    rows = await session.execute(
        select(Lead.id, Contact.name, Contact.phone_number, Lead.score, Lead.last_interaction_at)
        .join(Contact, Contact.id == Lead.contact_id)
        .where(*where)
        .order_by(Lead.score.desc().nulls_last(), Lead.last_interaction_at.desc().nulls_last(), Lead.id)
        .limit(SHOWN)
    )
    return HotLeads(total=total, items=[HotLead(**dict(zip(HotLead.model_fields, row, strict=True))) for row in rows])


async def missed(session: AsyncSession, now: datetime, *, demo: bool = False) -> MissedList:
    """Promised call backs first, then interested people nobody is going to call."""
    items: list[Missed] = []
    total = 0
    if not demo:  # a task does not say that it came from one
        promised = (Task.status == "open", Task.call_id.is_not(None), Task.title.like(f"{CALLBACK_TITLE}%"))
        total = (await session.execute(select(func.count()).select_from(Task).where(*promised))).scalar_one()
        rows = await session.execute(
            select(Task.id, Task.title, Task.call_id, Task.created_at, Contact.name, Call.phone_number)
            .outerjoin(Call, Call.id == Task.call_id)
            .outerjoin(Contact, Contact.id == Call.contact_id)
            .where(*promised).order_by(Task.created_at.desc(), Task.id).limit(SHOWN)
        )
        items = [
            Missed(
                reason="callback", id=row.id, question=row.title[len(CALLBACK_TITLE):], call_id=row.call_id,
                since=row.created_at, name=row.name, phone=row.phone_number,
            )
            for row in rows
        ]

    planned = exists().where(
        CallBrief.lead_id == Lead.id, CallBrief.workspace_id == Lead.workspace_id,
        CallBrief.status.in_((BriefStatus.SCHEDULED, BriefStatus.DIALING)),
    )
    where = (
        Lead.is_demo.is_(demo), Lead.stage.in_(_OPEN),
        Lead.temperature.in_((LeadTemperature.HOT, LeadTemperature.WARM)),
        Lead.followup_state != FollowUpState.PAUSED,  # the owner wants it left alone
        or_(Lead.no_answer_streak > 0, Lead.last_interaction_at < now - PATIENCE),
        or_(Lead.next_followup_at.is_(None), Lead.next_followup_at < now),
        ~planned,
        Contact.do_not_call.is_(False),
    )
    joined = select(func.count(Lead.id)).join(Contact, Contact.id == Lead.contact_id).where(*where)
    total += (await session.execute(joined)).scalar_one()
    if len(items) < SHOWN:
        rows = await session.execute(
            select(Lead.id, Lead.no_answer_streak, Lead.last_interaction_at, Lead.last_call_id,
                   Contact.name, Contact.phone_number)
            .join(Contact, Contact.id == Lead.contact_id)
            .where(*where).order_by(Lead.score.desc().nulls_last(), Lead.id).limit(SHOWN - len(items))
        )
        items += [
            Missed(
                reason="no_answer" if row.no_answer_streak else "waiting", id=row.id, name=row.name,
                phone=row.phone_number, since=row.last_interaction_at, call_id=row.last_call_id,
            )
            for row in rows
        ]
    return MissedList(total=total, items=items)


async def followups(
    session: AsyncSession, now: datetime, *, until: datetime | None = None, demo: bool = False
) -> FollowUps:
    """Calls to customers that are planned, and leads with a time but no call yet."""
    calls = [
        CallBrief.status == BriefStatus.SCHEDULED, CallBrief.is_series.is_(False), CallBrief.paused_at.is_(None),
        CallBrief.next_attempt_at >= now, CallBrief.self_demo.is_(demo),
        or_(CallBrief.requested_purpose.is_(None), CallBrief.requested_purpose != "personal_self"),
    ]
    has_call = exists().where(
        CallBrief.lead_id == Lead.id, CallBrief.workspace_id == Lead.workspace_id, *calls[:4]
    )
    leads = [
        Lead.next_followup_at >= now, Lead.followup_state == FollowUpState.ACTIVE, Lead.is_demo.is_(demo), ~has_call
    ]
    if until is not None:
        calls.append(CallBrief.next_attempt_at < until)
        leads.append(Lead.next_followup_at < until)
    total = (await session.execute(select(func.count(CallBrief.id)).where(*calls))).scalar_one()
    total += (await session.execute(select(func.count(Lead.id)).where(*leads))).scalar_one()
    rows = [
        *await session.execute(
            select(CallBrief.next_attempt_at, func.coalesce(CallBrief.target_name, Contact.name),
                   CallBrief.target_phone, CallBrief.lead_id)
            .outerjoin(Contact, Contact.id == CallBrief.contact_id)
            .where(*calls).order_by(CallBrief.next_attempt_at, CallBrief.id).limit(SHOWN)
        ),
        *await session.execute(
            select(Lead.next_followup_at, Contact.name, Contact.phone_number, Lead.id)
            .join(Contact, Contact.id == Lead.contact_id)
            .where(*leads).order_by(Lead.next_followup_at, Lead.id).limit(SHOWN)
        ),
    ]
    items = [FollowUp(at=at, name=name, phone=phone, lead_id=lead) for at, name, phone, lead in rows]
    return FollowUps(total=total, items=sorted(items, key=lambda i: i.at)[:SHOWN])


async def appointments(session: AsyncSession, start: datetime, until: datetime | None = None) -> list[Booking]:
    """What agents put in the calendar, soonest first. The time is in the event."""
    rows = await session.execute(
        select(Event.payload)
        .where(Event.type == EventType.APPOINTMENT_BOOKED, Event.occurred_at >= start - BOOKED_WITHIN)
        .order_by(Event.occurred_at.desc()).limit(500)
    )
    found = []
    for payload in rows.scalars():
        try:
            at = datetime.fromisoformat(payload["start"])
        except (KeyError, TypeError, ValueError):
            continue
        at = at if at.tzinfo else at.replace(tzinfo=timezone.utc)
        if at >= start and (until is None or at < until):
            found.append(Booking(
                at=at, name=payload.get("caller_name"), phone=payload.get("phone_number"),
                purpose=payload.get("purpose"), call_id=payload.get("call_id"),
            ))
    return sorted(found, key=lambda b: b.at)  # type: ignore[arg-type,return-value]


async def bookings(session: AsyncSession, start: datetime, *, demo: bool = False) -> Bookings:
    coming = [] if demo else await appointments(session, start)
    phones = {b.phone for b in coming if b.phone}
    where = [Lead.is_demo.is_(demo), Lead.stage == LeadStage.BOOKED]
    if phones:
        where.append(Contact.phone_number.not_in(phones))
    of_leads = select(Lead.id, Contact.name, Contact.phone_number, Lead.last_call_id).join(
        Contact, Contact.id == Lead.contact_id
    ).where(*where)
    total = (
        await session.execute(
            select(func.count(Lead.id)).join(Contact, Contact.id == Lead.contact_id).where(*where)
        )
    ).scalar_one()
    rows = await session.execute(
        of_leads.order_by(Lead.last_interaction_at.desc().nulls_last(), Lead.id).limit(SHOWN)
    )
    others = [Booking(at=None, name=r.name, phone=r.phone_number, lead_id=r.id, call_id=r.last_call_id) for r in rows]
    return Bookings(total=total + len(coming), items=[*coming, *others][:SHOWN])


# --------------------------------------------------------------------------- #
#  Analytics
# --------------------------------------------------------------------------- #


async def analytics(session: AsyncSession, *, now: datetime, days: int, demo: bool) -> AnalyticsOut:
    """The last ``days`` days of the owner's calendar, today included."""
    who = await owner(session)
    last = now.astimezone(who.zone).date()
    first = last - timedelta(days=days - 1)
    start, end = who.midnight(first), who.midnight(last + timedelta(days=1))

    local = func.timezone(who.zone.key, Call.created_at)
    calls = (
        select(
            cast(local, Date).label("day"),
            cast(func.extract("hour", local), Integer).label("hour"),
            case((_TALKED, func.coalesce(Call.language, "")), else_="").label("language"),
            *(column.label(name) for name, column in {
                "inbound": case((Call.direction == CallDirection.INBOUND, 1), else_=0),
                "outbound": case((Call.direction == CallDirection.OUTBOUND, 1), else_=0),
                "rang": case((_RANG, 1), else_=0),
                "answered": case((and_(_RANG, _TALKED), 1), else_=0),
                "talked": case((_TALKED, 1), else_=0),
            }.items()),
            Call.duration_s, Call.cost_total,
        )
        .where(Call.created_at >= start, Call.created_at < end, *_with_customers(who, demo=demo))
        .subquery()
    )
    c = calls.c
    # One pass over the calls for all three charts. ``which`` has a bit for each column not grouped by.
    which = func.grouping(c.day, c.hour, c.language)
    rows = (
        await session.execute(
            select(
                which.label("which"), c.day, c.hour, c.language, func.count().label("calls"),
                *(func.sum(c[name]).label(name) for name in ("inbound", "outbound", "rang", "answered", "talked")),
                func.sum(c.duration_s).label("seconds"), func.sum(c.cost_total).label("cost"),
            ).group_by(func.grouping_sets(c.day, c.hour, c.language))
        )
    ).all()
    by_day = {r.day: r for r in rows if r.which == 0b011}
    by_hour = {r.hour: r for r in rows if r.which == 0b101}
    by_language = sorted((r for r in rows if r.which == 0b110 and r.language), key=lambda r: (-r.talked, r.language))

    totals = CallCounts(**{
        name: sum(getattr(r, name) for r in by_day.values()) for name in CallCounts.model_fields
    })
    cost = float(sum(r.cost or 0 for r in by_day.values()))
    leads, converted = (
        await session.execute(
            select(func.count(), _count(Lead.stage.in_(_CONVERTED))).select_from(Lead).where(
                Lead.created_at >= start, Lead.created_at < end, Lead.is_demo.is_(demo), Lead.interactions > 0
            )
        )
    ).one()
    return AnalyticsOut(
        demo=demo, timezone=who.zone.key, first_day=first, last_day=last, totals=totals,
        answer_rate=_share(totals.answered, totals.rang),
        minutes=round(float(sum(r.seconds or 0 for r in by_day.values())) / 60, 1),
        cost_usd=round(cost, 4), leads=leads, converted=converted, conversion=_share(converted, leads),
        cost_per_lead_usd=round(cost / leads, 4) if leads else None,
        days=[
            DayPoint(date=day, calls=r.calls if r else 0, answered=r.talked if r else 0)
            for day, r in ((d, by_day.get(d)) for d in (first + timedelta(days=n) for n in range(days)))
        ],
        hours=[
            HourPoint(hour=hour, calls=r.calls if r else 0, answered=r.talked if r else 0)
            for hour, r in ((h, by_hour.get(h)) for h in range(24))
        ],
        languages=[LanguagePoint(language=r.language, calls=r.talked) for r in by_language],
    )


def _share(part: int, whole: int) -> float | None:
    return round(part / whole, 4) if whole else None


async def new_leads(session: AsyncSession, start: datetime, end: datetime) -> int:
    where = (Lead.created_at >= start, Lead.created_at < end, Lead.is_demo.is_(False), Lead.interactions > 0)
    return (await session.execute(select(func.count()).select_from(Lead).where(*where))).scalar_one()
