"""Pushes committed events to the open dashboards of their own workspace (ARCHITECTURE §8).

Events may be written by another process, so this one listens on Postgres
(``events.outbox.CHANNEL``). The message names a row; whose event it is comes from
that row, never from the message.

Best effort: ``GET /events?after=`` is the complete record, for a dashboard that
was closed.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from typing import Any

from sqlalchemy import select

from control_plane.db.models import Event, UserProfile, Workspace
from control_plane.db.session import engine, session_scope
from control_plane.events.outbox import CHANNEL
from control_plane.notify.notices import DASHBOARD, NotifyPrefs, notice_for
from control_plane.services.monitor import MonitorHub, hub
from control_plane.tenancy.scope import system_scope, with_scope

logger = logging.getLogger(__name__)

RETRY_S = 2.0
#: How often to check that the connection still works.
PING_S = 30.0
#: Events waiting to be pushed. Beyond it the newest are dropped.
MAX_WAITING = 1_000


def event_view(event: Event) -> dict[str, Any]:
    """An event as the API and the live stream show it."""
    return {
        "id": event.id,
        "event_uid": event.event_uid,
        "type": event.type,
        "subject_type": event.subject_type,
        "subject_id": event.subject_id,
        "payload": event.payload,
        "occurred_at": event.occurred_at.isoformat(),
    }


async def push(event_id: int, *, to: MonitorHub = hub) -> None:
    """Show one event to the dashboards of the workspace it belongs to."""
    with system_scope("events.live"):
        async with session_scope() as session:
            event = (await session.execute(select(Event).where(Event.id == event_id))).scalar_one_or_none()
    if event is None or event.workspace_id is None:
        return  # platform events are for admins, who read them under /admin
    message: dict[str, Any] = {"type": "workspace_event", "event": event_view(event)}
    if notice_for(event) is not None and (notice := await _notice(event)):
        message["notice"] = notice
    await to.publish(event.workspace_id, message)


async def _notice(event: Event) -> dict[str, str] | None:
    with with_scope(event.workspace_id):
        async with session_scope() as session:
            tz = (await session.execute(select(Workspace.timezone))).scalar_one_or_none()
            profile = (await session.execute(select(UserProfile))).scalar_one_or_none()
    notice = notice_for(event, (profile and profile.timezone) or tz)
    allowed = NotifyPrefs.load(profile and profile.notify_prefs).allow(DASHBOARD, event.type)
    return notice.as_dict() if notice and DASHBOARD in notice.channels and allowed else None


async def listen(stop: asyncio.Event, *, to: MonitorHub = hub) -> None:
    """Push events until ``stop`` is set. Reconnects for as long as it takes."""
    while not stop.is_set():
        try:
            await _listen(stop, to)
        except Exception as exc:  # noqa: BLE001 - the database may be away for a while
            logger.warning("live events: lost the database, trying again: %s", type(exc).__name__)
        if not stop.is_set():
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), RETRY_S)


async def _listen(stop: asyncio.Event, to: MonitorHub) -> None:
    waiting: asyncio.Queue[int | None] = asyncio.Queue(maxsize=MAX_WAITING)

    def on_notify(_connection: Any, _pid: int, _channel: str, message: str) -> None:
        workspace_id, _, event_id = message.rpartition(":")
        # Only a hint that saves a query: push() asks the row itself.
        if workspace_id and event_id.isdigit() and to.watches(workspace_id):
            with contextlib.suppress(asyncio.QueueFull):
                waiting.put_nowait(int(event_id))

    async with engine.connect() as connection:
        driver = (await connection.get_raw_connection()).driver_connection
        await driver.add_listener(CHANNEL, on_notify)
        stopped = asyncio.create_task(stop.wait())
        try:
            while not stopped.done():
                item = asyncio.create_task(waiting.get())
                done, _ = await asyncio.wait(
                    {item, stopped}, timeout=PING_S, return_when=asyncio.FIRST_COMPLETED
                )
                if item not in done:
                    item.cancel()
                    if not done:
                        await asyncio.wait_for(driver.execute("SELECT 1"), RETRY_S * 5)
                    continue
                try:
                    await push(item.result(), to=to)
                except Exception:  # noqa: BLE001 - one event must not end the stream
                    logger.exception("could not push event %s", item.result())
        finally:
            stopped.cancel()
            if not driver.is_closed():
                await driver.remove_listener(CHANNEL, on_notify)
