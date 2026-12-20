"""Event bus for the voice engine.

Every meaningful thing that happens on a call becomes an event: speech
boundaries, transcripts, provider failovers, tool calls, latency samples. The
live-monitoring WebSocket, the transcript recorder and the cost accountant are
all just subscribers - none of them are wired into the engine directly.

The bus is deliberately fire-and-forget. A slow or broken subscriber must never
add latency to the audio path, so handlers are dispatched without awaiting and
exceptions are logged rather than propagated.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from core.config.enums import StrEnum
from core.nlp.cards import CardFilter

logger = logging.getLogger(__name__)


class EventType(StrEnum):
    # -- lifecycle ---------------------------------------------------------
    SESSION_STARTED = "session.started"
    SESSION_READY = "session.ready"
    SESSION_ENDED = "session.ended"
    SESSION_ERROR = "session.error"

    # -- caller ------------------------------------------------------------
    USER_SPEECH_STARTED = "user.speech_started"
    USER_SPEECH_ENDED = "user.speech_ended"
    USER_TRANSCRIPT_INTERIM = "user.transcript_interim"
    USER_TRANSCRIPT_FINAL = "user.transcript_final"
    USER_INTERRUPTED_AGENT = "user.interrupted"

    # -- agent -------------------------------------------------------------
    AGENT_THINKING = "agent.thinking"
    AGENT_TRANSCRIPT = "agent.transcript"
    AGENT_SPEECH_STARTED = "agent.speech_started"
    AGENT_SPEECH_ENDED = "agent.speech_ended"
    AGENT_SPEECH_TRUNCATED = "agent.speech_truncated"
    #: A sentence of the model was not spoken (``core/engine/guards.py``). ``reason`` says why.
    AGENT_SPEECH_STOPPED = "agent.speech_stopped"

    # -- tools -------------------------------------------------------------
    TOOL_CALL_STARTED = "tool.started"
    TOOL_CALL_COMPLETED = "tool.completed"
    TOOL_CALL_FAILED = "tool.failed"
    #: The caller has heard the whole sentence that asks them to confirm an action.
    READBACK_DELIVERED = "tool.readback_delivered"

    # -- providers ---------------------------------------------------------
    PROVIDER_FAILOVER = "provider.failover"
    PROVIDER_ERROR = "provider.error"
    PROVIDER_TIMEOUT = "provider.timeout"
    PROVIDER_SKIPPED = "provider.skipped"
    PROVIDER_TTFB = "provider.ttfb"
    PROVIDER_STREAM_BROKEN = "provider.stream_broken"

    # -- language ----------------------------------------------------------
    LANGUAGE_DETECTED = "language.detected"
    LANGUAGE_SWITCHED = "language.switched"

    # -- observability -----------------------------------------------------
    TURN_COMPLETED = "turn.completed"
    LATENCY_SAMPLE = "metrics.latency"
    USAGE_SAMPLE = "metrics.usage"
    SILENCE_TIMEOUT = "call.silence_timeout"
    #: The callee picked up (outbound), or the first caller audio arrived.
    CALL_ANSWERED = "call.answered"
    #: A non-interruptible first message was played to its end (ARCHITECTURE §6.4).
    DISCLOSURE_COMPLETED = "disclosure.completed"
    #: PIN capture hit the engine's own time limit; the caller is heard again.
    PIN_CAPTURE_EXPIRED = "pin_capture.expired"
    CALL_TRANSFERRED = "call.transferred"
    CALL_ENDED_BY_AGENT = "call.ended_by_agent"


@dataclass
class Event:
    type: EventType
    #: Wall-clock epoch seconds - used for ordering in the dashboard timeline.
    timestamp: float = field(default_factory=lambda: time.time())
    data: dict[str, Any] = field(default_factory=dict)
    session_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "type": str(self.type),
            "timestamp": self.timestamp,
            "session_id": self.session_id,
            "data": self.data,
        }


Handler = Callable[[Event], None | Awaitable[None]]


class EventBus:
    """Async pub/sub scoped to one call.

    Supports wildcard subscription (``subscribe(None, handler)``) for the live
    monitor, which wants everything, and targeted subscription for components
    that care about one signal.
    """

    def __init__(self, session_id: str = "", history_size: int = 500) -> None:
        self.session_id = session_id
        self._handlers: dict[EventType | None, list[Handler]] = {}
        #: Recent events, replayed to a monitor that connects mid-call.
        self._history: deque[Event] = deque(maxlen=history_size)
        #: No subscriber and no record ever gets a payment card number.
        self._cards = CardFilter()
        self._tasks: set[asyncio.Task[None]] = set()
        self._closed = False

    # -- subscription ------------------------------------------------------

    def subscribe(self, event_type: EventType | None, handler: Handler) -> Callable[[], None]:
        """Register ``handler``. ``event_type=None`` subscribes to everything.

        Returns an unsubscribe callable.
        """
        self._handlers.setdefault(event_type, []).append(handler)

        def unsubscribe() -> None:
            try:
                self._handlers.get(event_type, []).remove(handler)
            except ValueError:
                pass

        return unsubscribe

    def on(self, *event_types: EventType) -> Callable[[Handler], Handler]:
        """Decorator form of :meth:`subscribe`."""

        def decorator(handler: Handler) -> Handler:
            for et in event_types:
                self.subscribe(et, handler)
            return handler

        return decorator

    # -- publishing --------------------------------------------------------

    def emit(self, event_type: EventType, **data: Any) -> Event:
        """Publish an event. Never blocks, never raises."""
        event = Event(type=event_type, data=data, session_id=self.session_id)

        if self._closed:
            return event

        self._cards.apply(event_type, data)

        self._history.append(event)

        for handler in (*self._handlers.get(event_type, ()), *self._handlers.get(None, ())):
            try:
                result = handler(event)
                if inspect.isawaitable(result):
                    # Detached: a subscriber must not sit in the audio path.
                    task = asyncio.create_task(_guard(result, event_type))
                    self._tasks.add(task)
                    task.add_done_callback(self._tasks.discard)
            except Exception:  # noqa: BLE001
                logger.exception("event handler failed for %s", event_type)

        return event

    # -- introspection -----------------------------------------------------

    def history(self, since: float = 0.0) -> list[Event]:
        return [e for e in self._history if e.timestamp >= since]

    async def drain(self, timeout: float = 2.0) -> None:
        """Wait for in-flight async handlers - used on clean shutdown."""
        if not self._tasks:
            return
        await asyncio.wait(set(self._tasks), timeout=timeout)

    async def aclose(self) -> None:
        self._closed = True
        await self.drain()
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._handlers.clear()


async def _guard(awaitable: Awaitable[None], event_type: EventType) -> None:
    try:
        await awaitable
    except asyncio.CancelledError:
        raise
    except Exception:  # noqa: BLE001
        logger.exception("async event handler failed for %s", event_type)
