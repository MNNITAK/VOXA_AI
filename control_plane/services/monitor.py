"""Live call monitoring hub.

The worker and the API are separate processes, so live state has to cross a
boundary. The flow is:

    worker  ──ingest WS──▶  MonitorHub  ──stream WS──▶  dashboard clients

The hub keeps an in-memory snapshot per active call plus a bounded event ring,
so a dashboard that connects mid-call immediately sees the current state and
recent history rather than an empty panel until the next event fires.

Every call belongs to one workspace and every reader names theirs, so no method
here can show one customer's live call to another. The workspace comes from the
call's database row (``api/internal.py``), never from the worker's message.

State here is deliberately ephemeral - it is a cache of what is happening *now*.
Durable records are written to the database when the call ends.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from core.nlp.cards import CardFilter, mask_transcript

logger = logging.getLogger(__name__)

#: Events retained per call for replay to a late-joining dashboard.
EVENT_HISTORY = 300

#: A call with no update for this long is presumed dead (worker crashed or
#: lost its connection) and is swept so the dashboard does not show ghosts.
STALE_AFTER_S = 120.0


@dataclass
class LiveCall:
    """Current state of one in-progress call."""

    call_id: str
    workspace_id: str
    snapshot: dict[str, Any] = field(default_factory=dict)
    events: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=EVENT_HISTORY))
    cards: CardFilter = field(default_factory=CardFilter)
    updated_at: float = field(default_factory=time.time)
    started_at: float = field(default_factory=time.time)

    def to_payload(self) -> dict[str, Any]:
        return {
            "call_id": self.call_id,
            "snapshot": self.snapshot,
            "events": list(self.events),
            "started_at": self.started_at,
            "updated_at": self.updated_at,
        }


class MonitorHub:
    """Fan-out hub for live call state."""

    def __init__(self) -> None:
        self._calls: dict[str, LiveCall] = {}
        #: Dashboard subscriber queues. Each gets its own so a slow client
        #: cannot block the others. Mapped to the workspace it may see.
        self._subscribers: dict[asyncio.Queue[dict[str, Any]], str] = {}
        self._lock = asyncio.Lock()

    # -- ingest (from the worker) -----------------------------------------

    def _live(self, call_id: str, workspace_id: str) -> LiveCall:
        call = self._calls.get(call_id)
        if call is None:
            call = self._calls[call_id] = LiveCall(call_id=call_id, workspace_id=workspace_id)
        elif call.workspace_id != workspace_id:
            raise ValueError(f"call {call_id} is live in another workspace")
        call.updated_at = time.time()
        return call

    async def publish_event(
        self, call_id: str, event: dict[str, Any], *, workspace_id: str
    ) -> None:
        call = self._live(call_id, workspace_id)
        if isinstance(event.get("data"), dict):
            call.cards.apply(str(event.get("type")), event["data"])
        call.events.append(event)
        await self._broadcast(
            workspace_id, {"type": "event", "call_id": call_id, "event": event}
        )

    async def publish_snapshot(
        self, call_id: str, snapshot: dict[str, Any], *, workspace_id: str
    ) -> None:
        if isinstance(snapshot.get("transcript"), list):
            snapshot = {**snapshot, "transcript": mask_transcript(snapshot["transcript"])}
        self._live(call_id, workspace_id).snapshot = snapshot
        await self._broadcast(
            workspace_id, {"type": "snapshot", "call_id": call_id, "snapshot": snapshot}
        )

    async def publish_vad(
        self, call_id: str, batch: dict[str, Any], *, workspace_id: str
    ) -> None:
        """Per-frame VAD telemetry, batched by the worker.

        Deliberately *not* stored on the LiveCall: at 50 frames a second this
        is a stream, not state, and keeping it would grow without bound for
        the whole call. A dashboard that connects late starts its VAD chart
        from the moment it connected, which is the correct behaviour for a
        live scope.
        """
        if call_id in self._calls:
            self._live(call_id, workspace_id)
        await self._broadcast(workspace_id, {"type": "vad", "call_id": call_id, "vad": batch})

    async def end_call(
        self, call_id: str, summary: dict[str, Any] | None = None, *, workspace_id: str
    ) -> None:
        self._calls.pop(call_id, None)
        await self._broadcast(
            workspace_id, {"type": "call_ended", "call_id": call_id, "summary": summary or {}}
        )

    async def publish(self, workspace_id: str, message: dict[str, Any]) -> None:
        """Send something that is not about one live call, such as a workspace event."""
        await self._broadcast(workspace_id, message)

    def watches(self, workspace_id: str) -> bool:
        """Whether any dashboard of this workspace is connected."""
        return workspace_id in self._subscribers.values()

    # -- subscribe (dashboard clients) ------------------------------------

    async def subscribe(self, workspace_id: str) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        async with self._lock:
            self._subscribers[queue] = workspace_id
        # Seed with current state so the UI paints immediately.
        await queue.put({"type": "bootstrap", "calls": self.active_calls(workspace_id)})
        return queue

    async def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        async with self._lock:
            self._subscribers.pop(queue, None)

    async def _broadcast(self, workspace_id: str, message: dict[str, Any]) -> None:
        if not self._subscribers:
            return
        stale: list[asyncio.Queue[dict[str, Any]]] = []
        for queue, theirs in list(self._subscribers.items()):
            if theirs != workspace_id:
                continue
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                # A client that cannot keep up gets dropped rather than
                # applying backpressure to the worker.
                logger.warning("dropping a monitor subscriber that fell behind")
                stale.append(queue)
        if stale:
            async with self._lock:
                for queue in stale:
                    self._subscribers.pop(queue, None)

    # -- reads -------------------------------------------------------------

    def active_calls(self, workspace_id: str) -> list[dict[str, Any]]:
        self.sweep()
        return [c.to_payload() for c in self._calls.values() if c.workspace_id == workspace_id]

    def get(self, call_id: str, workspace_id: str) -> dict[str, Any] | None:
        call = self._calls.get(call_id)
        return call.to_payload() if call and call.workspace_id == workspace_id else None

    def workspace_of(self, call_id: str) -> str | None:
        """For the ingest side: the workspace of a call that is already live."""
        call = self._calls.get(call_id)
        return call.workspace_id if call else None

    def active_count(self, workspace_id: str) -> int:
        return len(self.active_calls(workspace_id))

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    def sweep(self) -> None:
        """Drop calls whose worker stopped reporting."""
        cutoff = time.time() - STALE_AFTER_S
        stale = [cid for cid, call in self._calls.items() if call.updated_at < cutoff]
        for call_id in stale:
            logger.warning("sweeping stale live call %s", call_id)
            self._calls.pop(call_id, None)


#: Process-wide hub shared by the API routers.
hub = MonitorHub()
