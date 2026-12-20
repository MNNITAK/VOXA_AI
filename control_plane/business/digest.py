"""The owner's daily summary, at 20:00 of their day (§11.2 B5).

There is no loop over all workspaces: what happens during a day plans the summary
of that day, once, and a summary plans the next while something is coming up. So
a workspace where nothing happens costs nothing and hears nothing.

Sending is left to the notices (``control_plane.notify``): the event
``digest.ready`` goes to the dashboard, Telegram and email like any other.
Switched off is that event's type among the owner's muted ones.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from datetime import date, datetime, time, timedelta
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.business import queries
from control_plane.business.schemas import DigestIn, DigestOut
from control_plane.db.models import Event, User, UserProfile
from control_plane.db.session import session_scope
from control_plane.events.dispatcher import HandlerJob
from control_plane.events.outbox import emit
from control_plane.events.types import EventType
from control_plane.jobs import ClaimedJob, enqueue
from control_plane.notify import channels
from control_plane.notify.notices import NotifyPrefs
from control_plane.tenancy import require_tenant_scope
from control_plane.tenancy.queries import NotFound
from core.utils.clock import system_clock

logger = logging.getLogger(__name__)

AT = time(20, 0)
#: Payload ``{}``: something happened, so there will be a summary today.
PLAN_JOB = "digest.plan"
#: Payload ``{"day"}``, the owner's date it is for.
SEND_JOB = "digest.send"
#: After an outage. Later than that it would be yesterday's news.
TOO_LATE = timedelta(hours=10)

_HAPPENED = {
    EventType.CALL_ENDED, EventType.CALL_NOT_ANSWERED, EventType.CALLBACK_REQUESTED,
    EventType.APPOINTMENT_BOOKED, EventType.LEAD_CREATED,
}


def plan_after(event: Event) -> Iterable[HandlerJob]:
    if event.type in _HAPPENED:
        yield HandlerJob("digest", PLAN_JOB)


async def run_plan(_job: ClaimedJob) -> None:
    async with session_scope() as session:
        await _plan(session, await queries.owner(session), after=system_clock.now())


async def _plan(session: AsyncSession, who: queries.Owner, *, after: datetime) -> None:
    """The first 20:00 after ``after``. The key makes it one per day."""
    day = after.astimezone(who.zone).date()
    if _due(who, day) <= after:
        day += timedelta(days=1)
    await enqueue(session, SEND_JOB, {"day": day.isoformat()}, key=f"digest:{day}", run_at=_due(who, day))


def _due(who: queries.Owner, day: date) -> datetime:
    return datetime.combine(day, AT, who.zone)


async def run_send(job: ClaimedJob) -> None:
    day = date.fromisoformat(job.payload["day"])
    async with session_scope() as session:
        who = await queries.owner(session)
        due, now = _due(who, day), system_clock.now()
        if now < due:
            # The owner has moved west since it was planned. The day's own key is taken by this job.
            key = f"digest:{day}:{due.timestamp():.0f}"
            await enqueue(session, SEND_JOB, job.payload, key=key, run_at=due)
            return
        facts, coming = await summary(session, who, day)
        if coming:
            await _plan(session, who, after=max(due, now))
        profile = await _profile(session)
        prefs = NotifyPrefs.load(profile and profile.notify_prefs)
        if EventType.DIGEST_READY in prefs.muted or now - due > TOO_LATE or not any(facts.values()):
            return
        # A job may run twice; there is one summary of a day.
        uid = str(uuid.uuid5(uuid.NAMESPACE_URL, f"voxa:digest:{job.workspace_id}:{day}"))
        if (await session.execute(select(Event.id).where(Event.event_uid == uid))).first():
            return
        await emit(
            session, EventType.DIGEST_READY, subject_type="digest", subject_id=day.isoformat(), event_uid=uid,
            payload={"day": day.isoformat(), "language": prefs.language, **facts},
        )


async def summary(session: AsyncSession, who: queries.Owner, day: date) -> tuple[dict[str, Any], bool]:
    """The 24 hours until 20:00 of ``day`` and what the next 24 bring, and whether
    anything at all is still to come."""
    end, start = _due(who, day), _due(who, day - timedelta(days=1))
    soon = _due(who, day + timedelta(days=1))
    calls = await queries.counts(session, who, start, end)
    planned = await queries.followups(session, end, until=soon)
    coming = await queries.appointments(session, end)
    hot = await queries.hot_leads(session)
    happened = {
        "calls": calls.calls, "inbound": calls.inbound, "rang": calls.rang, "answered": calls.answered,
        "new_leads": await queries.new_leads(session, start, end),
        "followups": planned.total, "appointments": sum(b.at < soon for b in coming if b.at),
    }
    if not any(happened.values()):
        return {}, bool(coming or (await queries.followups(session, end)).total)
    facts = {
        **happened, "hot_leads": hot.total, "missed": (await queries.missed(session, end)).total,
        "hot_names": [lead.name or lead.phone for lead in hot.items[:3]],
    }
    return facts, bool(coming or planned.total or (await queries.followups(session, end)).total)


# --------------------------------------------------------------------------- #
#  The setting
# --------------------------------------------------------------------------- #


async def _profile(session: AsyncSession, *, lock: bool = False) -> UserProfile | None:
    query = select(UserProfile)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return (await session.execute(query)).scalar_one_or_none()


async def setting(session: AsyncSession) -> DigestOut:
    profile = await _profile(session)
    prefs = NotifyPrefs.load(profile and profile.notify_prefs)
    email = (profile and profile.notify_email) or (
        require_tenant_scope().user_id
        and (await session.execute(select(func.max(User.email)))).scalar_one_or_none()
    )
    return DigestOut(
        enabled=EventType.DIGEST_READY not in prefs.muted,
        language="hi" if prefs.language == "hi" else "en",
        at=AT.strftime("%H:%M"),
        timezone=(await queries.owner(session)).zone.key,
        telegram=bool(prefs.telegram and profile and profile.telegram_chat_id and channels.telegram_ready()),
        email=bool(prefs.email and email and channels.email_ready()),
    )


async def change(session: AsyncSession, wanted: DigestIn) -> None:
    profile = await _profile(session, lock=True)
    if profile is None:
        raise NotFound("there is no signed-in user to send a summary to")
    muted = set(NotifyPrefs.load(profile.notify_prefs).muted) - {EventType.DIGEST_READY.value}
    if not wanted.enabled:
        muted.add(EventType.DIGEST_READY.value)
    profile.notify_prefs = {**(profile.notify_prefs or {}), "muted": sorted(muted), "language": wanted.language}
