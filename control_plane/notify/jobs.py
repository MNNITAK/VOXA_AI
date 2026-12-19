"""One job per event and channel, so one channel's outage never repeats another's message.

Jobs run at least once. A second try may follow a message that did arrive, so it
says so: in the text on Telegram, by the same ``Message-ID`` in email.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator

from sqlalchemy import select

from control_plane.db.models import Event, User, UserProfile, Workspace
from control_plane.db.session import session_scope
from control_plane.events.dispatcher import HandlerJob
from control_plane.events.types import EventType
from control_plane.jobs import ClaimedJob
from control_plane.notify import channels
from control_plane.notify.notices import EMAIL, TELEGRAM, Notice, NotifyPrefs, admin_notice, notice_for
from control_plane.tenancy.scope import Scope, current, with_scope
from core.config.settings import get_settings

logger = logging.getLogger(__name__)

NOTIFY_JOB = "notify.send"
#: Doubling from 15 s: about an hour and a half.
MAX_ATTEMPTS = 10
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
            yield HandlerJob(f"notify.{channel}", NOTIFY_JOB, {"channel": channel}, MAX_ATTEMPTS)


async def run_notify_job(job: ClaimedJob) -> None:
    channel = job.payload["channel"]
    if isinstance(current.get(), Scope):
        found = await _for_owner(job.workspace_id, job.payload["event_id"], channel)
    else:
        found = await _for_admins(job.payload["event_id"])
    if found is None:
        return
    to, notice, uid = found
    text = f"{notice.title}\n\n{notice.body}" if channel == TELEGRAM else notice.body
    try:
        if channel == TELEGRAM:
            if job.attempt > 1:
                text = f"{text}\n\n{REPEAT}"
            await channels.send_telegram(to, text)
        else:
            await channels.send_email(to, notice.title, text, message_id=uid)
    except channels.Undeliverable as exc:
        logger.warning("event %s: not sent by %s: %s", job.payload["event_id"], channel, exc)


async def _for_owner(workspace_id: str, event_id: int, channel: str) -> tuple[str, Notice, str] | None:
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
        return to, notice, event.event_uid


async def _for_admins(event_id: int) -> tuple[str, Notice, str] | None:
    to = get_settings().admin_telegram_chat_id
    if not to or not channels.telegram_ready():
        return None
    async with session_scope() as session:
        event = (await session.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
    return (to, admin_notice(event), event.event_uid) if event else None
