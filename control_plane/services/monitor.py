"""Live call monitoring hub.

The worker and the API are separate processes, so live state has to cross a
boundary. The flow is:

    worker  ──ingest WS──▶  MonitorHub  ──stream WS──▶  dashboard clients

The hub keeps an in-memory snapshot per active call plus a bounded event ring,
so a dashboard that connects mid-call immediately sees the current state and
recent history rather than an empty panel until the next event fires.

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
    snapshot: dict[str, Any] = field(default_factory=dict)
    events: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=EVENT_HISTORY))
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
        #: cannot block the others.
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()
        self._lock = asyncio.Lock()

    # -- ingest (from the worker) -----------------------------------------

    async def publish_event(self, call_id: str, event: dict[str, Any]) -> None:
        call = self._calls.get(call_id)
        if call is None:
            call = LiveCall(call_id=call_id)
            self._calls[call_id] = call

        call.events.append(event)
        call.updated_at = time.time()
        await self._broadcast({"type": "event", "call_id": call_id, "event": event})

    async def publish_snapshot(self, call_id: str, snapshot: dict[str, Any]) -> None:
        call = self._calls.get(call_id)
        if call is None:
            call = LiveCall(call_id=call_id)
            self._calls[call_id] = call

        call.snapshot = snapshot
        call.updated_at = time.time()
        await self._broadcast({"type": "snapshot", "call_id": call_id, "snapshot": snapshot})

    async def publish_vad(self, call_id: str, batch: dict[str, Any]) -> None:
        """Per-frame VAD telemetry, batched by the worker.

        Deliberately *not* stored on the LiveCall: at 50 frames a second this
        is a stream, not state, and keeping it would grow without bound for
        the whole call. A dashboard that connects late starts its VAD chart
        from the moment it connected, which is the correct behaviour for a
        live scope.
        """
        call = self._calls.get(call_id)
        if call is not None:
            call.updated_at = time.time()
        await self._broadcast({"type": "vad", "call_id": call_id, "vad": batch})

    async def end_call(self, call_id: str, summary: dict[str, Any] | None = None) -> None:
        self._calls.pop(call_id, None)
        await self._broadcast(
            {"type": "call_ended", "call_id": call_id, "summary": summary or {}}
        )

    # -- subscribe (dashboard clients) ------------------------------------

    async def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=256)
        async with self._lock:
            self._subscribers.add(queue)
        # Seed with current state so the UI paints immediately.
        await queue.put({"type": "bootstrap", "calls": self.active_calls()})
        return queue

    async def unsubscribe(self, queue: asyncio.Queue[dict[str, Any]]) -> None:
        async with self._lock:
            self._subscribers.discard(queue)

    async def _broadcast(self, message: dict[str, Any]) -> None:
        if not self._subscribers:
            return
        stale: list[asyncio.Queue[dict[str, Any]]] = []
        for queue in list(self._subscribers):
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
                    self._subscribers.discard(queue)

    # -- reads -------------------------------------------------------------

    def active_calls(self) -> list[dict[str, Any]]:
        self.sweep()
        return [c.to_payload() for c in self._calls.values()]

    def get(self, call_id: str) -> dict[str, Any] | None:
        call = self._calls.get(call_id)
        return call.to_payload() if call else None

    @property
    def active_count(self) -> int:
        self.sweep()
        return len(self._calls)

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
