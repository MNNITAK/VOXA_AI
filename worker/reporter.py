"""Streams live call state from the worker to the control plane.

Reporting is strictly best-effort. If the control plane is down, restarting or
unreachable, calls must keep working - a monitoring outage is not a call outage.
So every failure path here degrades to buffering and eventually to dropping,
never to raising into the engine.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from typing import Any

import aiohttp

from core.engine.events import Event
from core.engine.session import VoiceSession

logger = logging.getLogger(__name__)

#: How often we push a full state snapshot, independent of events. Gives a
#: dashboard that connects mid-call something complete to render immediately.
SNAPSHOT_INTERVAL_S = 2.0

#: Events buffered while disconnected. Beyond this the oldest are dropped -
#: unbounded buffering during a long outage would exhaust worker memory.
MAX_BUFFER = 500


class MonitorReporter:
    """WebSocket client for the control plane's monitor ingest endpoint."""

    def __init__(self, base_url: str, *, api_key: str | None = None) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=MAX_BUFFER)
        self._sender: asyncio.Task[None] | None = None
        self._snapshotter: asyncio.Task[None] | None = None
        self._closed = False

    @property
    def _ws_url(self) -> str:
        scheme = "wss" if self.base_url.startswith("https") else "ws"
        host = self.base_url.split("://", 1)[-1]
        url = f"{scheme}://{host}/api/v1/monitor/ingest"
        return f"{url}?api_key={self.api_key}" if self.api_key else url

    # -- lifecycle ---------------------------------------------------------

    async def start(self) -> None:
        self._session = aiohttp.ClientSession()
        self._sender = asyncio.create_task(self._send_loop(), name="monitor-sender")

    async def attach(self, session: VoiceSession) -> None:
        """Mirror a session's events to the control plane."""
        session.events.subscribe(None, lambda event: self._enqueue_event(session.call_id, event))
        self._snapshotter = asyncio.create_task(
            self._snapshot_loop(session), name="monitor-snapshots"
        )

    async def aclose(self) -> None:
        self._closed = True
        for task in (self._snapshotter, self._sender):
            if task and not task.done():
                task.cancel()
        pending = [t for t in (self._snapshotter, self._sender) if t]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

        if self._ws and not self._ws.closed:
            with contextlib.suppress(Exception):
                await self._ws.close()
        if self._session and not self._session.closed:
            await self._session.close()

    # -- publishing --------------------------------------------------------

    def _enqueue_event(self, call_id: str, event: Event) -> None:
        self._enqueue({"type": "event", "call_id": call_id, "event": event.to_dict()})

    def _enqueue(self, message: dict[str, Any]) -> None:
        if self._closed:
            return
        try:
            self._queue.put_nowait(message)
        except asyncio.QueueFull:
            # Drop the oldest rather than the newest: current state matters
            # more than history when a monitor is catching up.
            with contextlib.suppress(asyncio.QueueEmpty):
                self._queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                self._queue.put_nowait(message)

    async def _snapshot_loop(self, session: VoiceSession) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(SNAPSHOT_INTERVAL_S)
                self._enqueue(
                    {
                        "type": "snapshot",
                        "call_id": session.call_id,
                        "snapshot": session.snapshot(),
                    }
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.debug("snapshot loop stopped", exc_info=True)

    async def report_call_ended(self, call_id: str, result: dict[str, Any]) -> None:
        """Send the final record and wait briefly for it to be acknowledged.

        This one message actually matters - it is what writes the durable call
        record - so unlike events it gets a synchronous HTTP retry if the socket
        is unavailable.
        """
        message = {"type": "call_ended", "call_id": call_id, "result": result}

        if self._ws and not self._ws.closed:
            with contextlib.suppress(Exception):
                await self._ws.send_str(json.dumps(message))
                await self._drain(timeout=3.0)
                return

        await self._post_fallback(message)

    async def _post_fallback(self, message: dict[str, Any]) -> None:
        if self._session is None or self._session.closed:
            logger.error("cannot report call end: no HTTP session")
            return

        headers = {"X-API-Key": self.api_key} if self.api_key else {}
        try:
            async with self._session.post(
                f"{self.base_url}/api/v1/monitor/ingest/event",
                json=message,
                headers=headers,
                timeout=aiohttp.ClientTimeout(total=10),
            ) as resp:
                if resp.status >= 400:
                    logger.error("call-end report rejected: HTTP %s", resp.status)
        except Exception as exc:  # noqa: BLE001
            logger.error("call-end report failed: %s", exc)

    async def _drain(self, *, timeout: float = 2.0) -> None:
        deadline = asyncio.get_running_loop().time() + timeout
        while not self._queue.empty() and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)

    # -- transport ---------------------------------------------------------

    async def _send_loop(self) -> None:
        """Maintain the socket and drain the queue, reconnecting as needed."""
        backoff = 1.0
        while not self._closed:
            try:
                if self._ws is None or self._ws.closed:
                    await self._connect()
                    backoff = 1.0

                message = await self._queue.get()
                if self._ws and not self._ws.closed:
                    await self._ws.send_str(json.dumps(message))

            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.warning("monitor connection lost (%s); retrying in %.0fs", exc, backoff)
                self._ws = None
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 30.0)

    async def _connect(self) -> None:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
        self._ws = await self._session.ws_connect(self._ws_url, heartbeat=20.0)
        logger.info("connected to control plane monitor at %s", self.base_url)


class NullReporter:
    """No-op reporter for standalone worker runs and tests."""

    async def start(self) -> None: ...
    async def attach(self, session: VoiceSession) -> None: ...
    async def report_call_ended(self, call_id: str, result: dict[str, Any]) -> None: ...
    async def aclose(self) -> None: ...
