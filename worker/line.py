"""Whether the phone was answered, and telling the control plane (ARCHITECTURE §5.2).

LiveKit puts the callee in the room while the phone still rings, and moves the
participant's ``sip.callStatus`` to ``active`` when they pick up. A
:class:`Line` watches for that, for the line closing first, and for neither
happening within :data:`ANSWER_TIMEOUT_S`.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Any

from livekit import rtc

from worker.delivery import Delivery

logger = logging.getLogger(__name__)

#: How long a dialled phone may go unanswered, counted from when the worker is
#: ready. Longer than the dial's own 30 s, so it only ends calls nothing else did.
ANSWER_TIMEOUT_S = 45.0
#: The control plane gives a call up after 90 s without one.
HEARTBEAT_S = 30.0

SIP_STATUS = "sip.callStatus"


class Line:
    """One call's phone line. ``dialled``: we called them, so it may not be answered."""

    def __init__(
        self, room: rtc.Room, delivery: Delivery, call_id: str, call_token: str, *, dialled: bool
    ) -> None:
        self.room = room
        self.delivery = delivery
        self.call_id = call_id
        self.call_token = call_token
        self.dialled = dialled
        #: Epoch seconds; None while it rings.
        self.answered_at: float | None = None
        #: Why nobody answered: LiveKit's disconnect reason, or ``timeout``.
        self.failure: str | None = None
        self._failed_at: float | None = None
        #: Seen ringing. A carrier may ring the phone and then say it had no channel.
        self._rang = False
        self._failed = asyncio.Event()
        self._answered = asyncio.Event()
        self._tasks: list[asyncio.Task[Any]] = []

    def start(self) -> None:
        self._tasks.append(asyncio.create_task(self._heartbeats(), name="line-heartbeat"))
        if not self.dialled:
            self._answer()
            return
        self.room.on("participant_connected", self._look)
        self.room.on("participant_attributes_changed", lambda _changed, who: self._look(who))
        self.room.on("participant_disconnected", self._left)
        self.room.on("disconnected", self._room_closed)
        for participant in list(self.room.remote_participants.values()):
            self._look(participant)
        self._tasks.append(asyncio.create_task(self._time_out(), name="line-timeout"))

    async def wait_answered(self) -> None:
        await self._answered.wait()

    async def wait_unanswered(self) -> None:
        """Returns if the call ends before it is answered; otherwise never."""
        await self._failed.wait()

    def _not_answered(self) -> dict[str, Any]:
        return {"reason": self.failure or "", "ended_at": self._failed_at, "rang": self._rang}

    def hold_not_answered(self) -> None:
        """Keep the report on disk until :meth:`report_not_answered` has sent it."""
        self.delivery.hold(self.call_id, self.call_token, "not-answered", self._not_answered())

    async def report_not_answered(self) -> None:
        await self.delivery.send(self.call_id, self.call_token, "not-answered", self._not_answered())

    async def aclose(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)

    # -- what the room says ------------------------------------------------

    def _look(self, participant: rtc.RemoteParticipant) -> None:
        status = participant.attributes.get(SIP_STATUS)
        self._rang = self._rang or status == "ringing"
        if status == "active":
            self._answer()

    def _left(self, participant: rtc.RemoteParticipant) -> None:
        if participant.kind == rtc.ParticipantKind.PARTICIPANT_KIND_SIP:
            self._fail(_reason(getattr(participant, "disconnect_reason", None)))

    def _room_closed(self, reason: Any = None) -> None:
        self._fail(_reason(reason) or "ROOM_CLOSED")

    def _answer(self) -> None:
        if self.answered_at is not None or self.failure is not None:
            return
        self.answered_at = time.time()
        self._answered.set()
        # In the background: the caller is waiting to hear us. Not spooled: the
        # final report carries the same time.
        self._tasks.append(
            asyncio.create_task(
                self.delivery.send(
                    self.call_id,
                    self.call_token,
                    "started",
                    {"answered_at": self.answered_at},
                    durable=False,
                ),
                name="line-started",
            )
        )

    def _fail(self, reason: str) -> None:
        if self.answered_at is not None or self.failure is not None:
            return
        self.failure = reason or "UNKNOWN_REASON"
        self._failed_at = time.time()
        logger.info("call %s: not answered (%s)", self.call_id, self.failure)
        self._failed.set()

    async def _time_out(self) -> None:
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._answered.wait(), ANSWER_TIMEOUT_S)
            return
        self._fail("timeout")

    async def _heartbeats(self) -> None:
        while True:
            await self.delivery.beat(self.call_id, self.call_token)
            await asyncio.sleep(HEARTBEAT_S)


def _reason(value: Any) -> str:
    """The name of a ``rtc.DisconnectReason``; empty when there is none."""
    if value is None:
        return ""
    try:
        return rtc.DisconnectReason.Name(value)
    except (TypeError, ValueError):
        return str(value)[:64]
