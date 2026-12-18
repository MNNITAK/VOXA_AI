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

#: How often VAD frames are batched to the live monitor. At 20 ms frames this
#: is ~10 frames per message: five messages a second instead of fifty, with
#: every original 20 ms timestamp preserved inside the batch. Sending frames
#: individually would put 50 messages/sec/call through the fan-out for no
#: extra information.
VAD_LIVE_INTERVAL_S = 0.2

#: Frames per live batch. A stalled publisher must not suddenly emit a
#: thousand-frame message; past this the oldest are dropped, because on a live
#: scope the newest data is the point.
VAD_LIVE_MAX_FRAMES = 120

#: How often sealed trace chunks are uploaded. Bulk and durable, so it does
#: not share the event socket - the event queue drops under pressure by
#: design, which is right for events and wrong for a trace.
VAD_UPLOAD_INTERVAL_S = 15.0


class MonitorReporter:
    """WebSocket client for the control plane's monitor ingest endpoint."""

    def __init__(
        self, base_url: str, *, service_token: str | None = None, call_token: str = ""
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._call_token = call_token
        self._headers = {"X-Call-Token": call_token}
        if service_token:
            self._headers["X-Service-Token"] = service_token
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=MAX_BUFFER)
        self._sender: asyncio.Task[None] | None = None
        self._snapshotter: asyncio.Task[None] | None = None
        self._vad_live: asyncio.Task[None] | None = None
        self._vad_upload: asyncio.Task[None] | None = None
        self._closed = False

    @property
    def _ws_url(self) -> str:
        scheme = "wss" if self.base_url.startswith("https") else "ws"
        host = self.base_url.split("://", 1)[-1]
        return f"{scheme}://{host}/internal/v1/monitor/ingest"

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
        # Two VAD tasks with different guarantees: the live one is lossy and
        # fast, the upload one is durable and slow. Conflating them would mean
        # either dropping trace data under pressure or holding up the scope.
        self._vad_live = asyncio.create_task(self._vad_live_loop(session), name="vad-live")
        self._vad_upload = asyncio.create_task(
            self._vad_upload_loop(session), name="vad-upload"
        )

    async def aclose(self) -> None:
        self._closed = True
        tasks = (self._snapshotter, self._vad_live, self._vad_upload, self._sender)
        for task in tasks:
            if task and not task.done():
                task.cancel()
        pending = [t for t in tasks if t]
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

    # -- VAD telemetry -----------------------------------------------------

    async def _vad_live_loop(self, session: VoiceSession) -> None:
        """Drain the recorder's live window onto the event socket, batched."""
        try:
            while not self._closed:
                await asyncio.sleep(VAD_LIVE_INTERVAL_S)
                trace = getattr(session, "vad_trace", None)
                if trace is None:
                    return
                frames = trace.drain_live()
                if not frames:
                    continue
                if len(frames) > VAD_LIVE_MAX_FRAMES:
                    frames = frames[-VAD_LIVE_MAX_FRAMES:]
                self._enqueue(
                    {
                        "type": "vad",
                        "call_id": session.call_id,
                        "vad": {
                            "frame_ms": trace.frame_ms,
                            "config": trace.config,
                            "frames": frames,
                        },
                    }
                )
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            # A broken scope is never a broken call.
            logger.debug("vad live loop stopped", exc_info=True)

    async def _vad_upload_loop(self, session: VoiceSession) -> None:
        try:
            while not self._closed:
                await asyncio.sleep(VAD_UPLOAD_INTERVAL_S)
                await self._upload_vad(session)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.debug("vad upload loop stopped", exc_info=True)

    async def _upload_vad(self, session: VoiceSession, *, final: bool = False) -> None:
        """POST sealed chunks. Best-effort, like everything else here.

        Chunks are dropped rather than retried indefinitely: the recorder has
        already moved on, and a worker holding a growing backlog of trace data
        for an unreachable control plane is a memory leak with extra steps.
        """
        trace = getattr(session, "vad_trace", None)
        if trace is None:
            return
        if final:
            trace.flush()
        chunks = trace.drain_chunks()
        if not chunks:
            return
        if self._session is None or self._session.closed:
            return

        body = {"header": trace.header(), "chunks": [c.to_wire() for c in chunks]}
        try:
            async with self._session.post(
                f"{self.base_url}/internal/v1/calls/{session.call_id}/vad/chunks",
                json=body,
                headers=self._headers,
                timeout=aiohttp.ClientTimeout(total=20),
            ) as resp:
                if resp.status >= 400:
                    logger.warning("vad chunk upload rejected: HTTP %s", resp.status)
        except Exception as exc:  # noqa: BLE001
            logger.warning("vad chunk upload failed, dropping %d chunks: %s", len(chunks), exc)

    async def report_vad_final(self, session: VoiceSession) -> None:
        """Ship whatever is left. Called once, as the call winds down."""
        await self._upload_vad(session, final=True)

    async def report_call_ended(self, call_id: str, result: dict[str, Any]) -> None:
        """Send the final record and wait briefly for it to be acknowledged.

        This one message actually matters - it is what writes the durable call
        record - so unlike events it gets a synchronous HTTP retry if the socket
        is unavailable.
        """
        message = {
            "type": "call_ended",
            "call_id": call_id,
            "call_token": self._call_token,
            "result": result,
        }

        if self._ws and not self._ws.closed:
            with contextlib.suppress(Exception):
                await self._ws.send_str(json.dumps(message))
                await self._drain(timeout=3.0)
                return

        await self._post_fallback(call_id, result)

    async def _post_fallback(self, call_id: str, result: dict[str, Any]) -> None:
        if self._session is None or self._session.closed:
            logger.error("cannot report call end: no HTTP session")
            return

        try:
            async with self._session.post(
                f"{self.base_url}/internal/v1/calls/{call_id}/ended",
                json=result,
                headers=self._headers,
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
        self._ws = await self._session.ws_connect(
            self._ws_url, headers=self._headers, heartbeat=20.0
        )
        logger.info("connected to control plane monitor at %s", self.base_url)


class NullReporter:
    """No-op reporter for standalone worker runs and tests."""

    async def start(self) -> None: ...
    async def attach(self, session: VoiceSession) -> None: ...
    async def report_vad_final(self, session: VoiceSession) -> None: ...
    async def report_call_ended(self, call_id: str, result: dict[str, Any]) -> None: ...
    async def aclose(self) -> None: ...
