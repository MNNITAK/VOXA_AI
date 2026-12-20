"""One job per event and channel, so one channel's outage never repeats another's message.

Jobs run at least once. A second try may follow a message that did arrive, so it
says so: in the text on Telegram, by the same ``Message-ID`` in email.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import select

from control_plane.db.models import Event, User, UserProfile, Workspace
from control_plane.db.session import session_scope
from control_plane.events.dispatcher import HandlerJob
from control_plane.events.types import EventType
from control_plane.jobs import ClaimedJob
from control_plane.notify import channels
from control_plane.notify.notices import EMAIL, SECURITY, TELEGRAM, Notice, NotifyPrefs, admin_notice, notice_for
from control_plane.security import ratelimit
from control_plane.tenancy.scope import Scope, current, with_scope
from core.config.settings import get_settings
from core.utils.clock import system_clock

logger = logging.getLogger(__name__)

NOTIFY_JOB = "notify.send"
#: Doubling from 15 s: about an hour and a half.
MAX_ATTEMPTS = 10
#: Messages to one owner per channel and hour. The next one says that more were
#: held back, and then there is silence until the hour is over.
PER_HOUR = 20
ADMIN_PER_HOUR = 30
#: Job priorities. Security notices also pass the hourly limit.
#: Nothing else: what a tenant can cause for free must not pass others' jobs.
URGENT, NORMAL = 10, 100
REPEAT = "(Sent again: you may have received this already.)"


def jobs_for(event: Event) -> Iterator[HandlerJob]:
    """The dispatcher's consumer: which channels this event goes to.

    The preferences are read when the job runs; this only rules out the rest.
    """
    if event.workspace_id is None:
        dead_kind = (event.payload or {}).get("kind")
        if event.type == EventType.SYSTEM_JOB_DEAD and dead_kind == NOTIFY_JOB:
            return  # reporting a failed report would go round for ever
        yield HandlerJob("notify.telegram", NOTIFY_JOB, {"channel": TELEGRAM}, MAX_ATTEMPTS)
        return
    notice = notice_for(event)
    for channel in (TELEGRAM, EMAIL):
        if notice is not None and channel in notice.channels:
            yield HandlerJob(f"notify.{channel}", NOTIFY_JOB, {"channel": channel}, MAX_ATTEMPTS, _priority(event.type))


def _priority(type: str) -> int:
    return URGENT if type in SECURITY else NORMAL


@dataclass(frozen=True)
class Message:
    to: str
    notice: Notice
    uid: str
    #: Messages per hour; None for no limit.
    per_hour: int | None


async def run_notify_job(job: ClaimedJob) -> None:
    channel = job.payload["channel"]
    if isinstance(current.get(), Scope):
        found = await _for_owner(job.workspace_id, job.payload["event_id"], channel)
    else:
        found = await _for_admins(job.payload["event_id"])
    if found is None:
        return
    whose = f"{channel}:{job.workspace_id or 'platform'}"
    now = system_clock.now()
    notice, counted = await _within_limit(found, whose, now)
    if notice is None:
        logger.info("event %s: held back, %s has had enough this hour", job.payload["event_id"], whose)
        return
    text = f"{notice.title}\n\n{notice.body}" if channel == TELEGRAM else notice.body
    try:
        if channel == TELEGRAM:
            if job.attempt > 1:
                text = f"{text}\n\n{REPEAT}"
            await channels.send_telegram(found.to, text)
        else:
            await channels.send_email(found.to, notice.title, text, message_id=found.uid)
    except channels.Undeliverable as exc:
        logger.warning("event %s: not sent by %s: %s", job.payload["event_id"], channel, exc)
    except channels.TryLater:
        async with session_scope() as session:  # it was not sent, so it does not count
            for key in counted:
                await ratelimit.give_back(session, key, window_s=ratelimit.HOUR_S, now=now)
        raise


async def _within_limit(found: Message, whose: str, now: datetime) -> tuple[Notice | None, list[str]]:
    """What to send, if anything, and the counters that were raised for it."""
    if found.per_hour is None:
        return found.notice, []
    sent, more = f"notify:{whose}", f"notify_more:{whose}"
    hour = {"window_s": ratelimit.HOUR_S, "now": now}
    async with session_scope() as session:
        if await ratelimit.hit(session, sent, limit=found.per_hour, **hour):
            return found.notice, [sent]
        first = await ratelimit.hit(session, more, limit=1, **hour)
    if not first:
        return None, []
    return Notice(
        "More messages were held back",
        f"You have had {found.per_hour} messages this hour, so the rest of this hour's are not sent here. "
        "Nothing is lost: they are all in your dashboard. Security alerts are always sent.",
    ), [more]


async def _for_owner(workspace_id: str, event_id: int, channel: str) -> Message | None:
    async with session_scope() as session:
        event = (await session.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
        owner = (await session.execute(select(Workspace.owner_user_id, Workspace.timezone))).one_or_none()
        profile = (await session.execute(select(UserProfile))).scalar_one_or_none()
        if event is None or owner is None:
            return None
        if not NotifyPrefs.load(profile and profile.notify_prefs).allow(channel, event.type):
            return None
        notice = notice_for(event, (profile and profile.timezone) or owner.timezone)
        if notice is None:
            return None
        if channel == TELEGRAM:
            to = profile and profile.telegram_chat_id
            ready = channels.telegram_ready()
        else:
            to = profile and profile.notify_email
            if not to and owner.owner_user_id:
                with with_scope(workspace_id, user_id=owner.owner_user_id):
                    to = (await session.execute(select(User.email))).scalar_one_or_none()
            ready = channels.email_ready()
        if not to or not ready:
            logger.info("event %s: the owner has no %s to be told on", event_id, channel)
            return None
        return Message(to, notice, event.event_uid, None if event.type in SECURITY else PER_HOUR)


async def _for_admins(event_id: int) -> Message | None:
    to = get_settings().admin_telegram_chat_id
    if not to or not channels.telegram_ready():
        return None
    async with session_scope() as session:
        event = (await session.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
    return Message(to, admin_notice(event), event.event_uid, ADMIN_PER_HOUR) if event else None
