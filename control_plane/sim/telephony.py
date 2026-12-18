"""``FakeTelephony``: the ``fake`` dial backend, with scripted outcomes.

It executes the same five journal steps as the LiveKit backend (ARCHITECTURE
§5.2), in the same order, against rooms that exist only in memory. Dial it
through ``control_plane.services.telephony.place_call`` like any other backend:
permit verification and single use are therefore real.
"""

from __future__ import annotations

import asyncio
import itertools
import logging
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from control_plane.compliance.permit import AttemptJournal, DialPermit
from control_plane.services import telephony
from control_plane.services.telephony import DispatchResult, TelephonyError
from core.briefs.plan import CallPlan
from core.config.enums import CallStatus, StrEnum
from core.config.settings import get_settings
from core.sim.vtime import LoopClock, current_virtual_loop, real_io
from core.utils.clock import Clock, system_clock

logger = logging.getLogger(__name__)

#: How often a ringing phone checks that the call is still wanted (§5.4).
CANCEL_POLL_S = 1.0
#: ``ringing_timeout`` of the real SIP request (§5.2 step 5).
RINGING_TIMEOUT_S = 30.0


class FakeTelephonyForbidden(RuntimeError):
    """The fake backend was used where a real one is expected."""


class DialAborted(TelephonyError):
    """The permit was already used, the brief cancelled, or the lease lost. Nothing was dialled."""


class Outcome(StrEnum):
    ANSWERED = "answered"
    #: SIP says answered; a machine is talking. Pair it with the ``voicemail`` persona.
    VOICEMAIL = "voicemail"
    BUSY = "busy"
    NO_ANSWER = "no_answer"
    #: The callee pressed decline (603).
    REJECTED = "rejected"
    #: The trunk failed after the SIP request (503).
    PROVIDER_ERROR = "provider_error"
    #: LiveKit refused the agent dispatch; no SIP request was ever made.
    DISPATCH_ERROR = "dispatch_error"


_SIP_CODES = {
    Outcome.ANSWERED: 200,
    Outcome.VOICEMAIL: 200,
    Outcome.BUSY: 486,
    Outcome.NO_ANSWER: 480,
    Outcome.REJECTED: 603,
    Outcome.PROVIDER_ERROR: 503,
}
_CANCELLED_WHILE_RINGING = 487


def call_status_for(sip_code: int) -> str:
    """The outcome mapping of ARCHITECTURE §2.1 L6."""
    if sip_code == 200:
        return "answered"
    if sip_code in (486, 600):
        return CallStatus.BUSY.value
    if sip_code in (408, 480, 487):
        return CallStatus.NO_ANSWER.value
    return CallStatus.FAILED.value


@dataclass(frozen=True)
class Dial:
    """What happens on one dial."""

    outcome: Outcome = Outcome.ANSWERED
    ring_s: float = 6.0

    @property
    def rings_for(self) -> float:
        return RINGING_TIMEOUT_S if self.outcome is Outcome.NO_ANSWER else self.ring_s


@dataclass
class FakeRoom:
    """A LiveKit room. The worker is dispatched into it before the phone rings."""

    name: str
    plan: CallPlan
    dispatch_id: str
    answered: asyncio.Event = field(default_factory=asyncio.Event)
    answered_at: datetime | None = None
    deleted: asyncio.Event = field(default_factory=asyncio.Event)
    worker: asyncio.Task[Any] | None = None


#: Plays the worker process: runs from dispatch, before the phone rings.
#: ``room.answered`` is set on pick-up. Cancelled when the room is deleted.
Worker = Callable[[FakeRoom], Awaitable[Any]]


def _refuse_outside_simulation() -> None:
    settings = get_settings()
    if settings.is_production or not settings.fake_telephony:
        raise FakeTelephonyForbidden(
            "FakeTelephony needs TELEPHONY_BACKEND=fake and never runs with ENVIRONMENT=production"
        )


class FakeTelephony:
    """A :class:`~control_plane.services.telephony.DialBackend` with no network.

    Ring time passes on the running virtual loop, or by advancing ``clock`` when
    it is a ``FakeClock``. It never sleeps for real.
    """

    def __init__(
        self, *, worker: Worker | None = None, clock: Clock | None = None, default: Dial | Outcome = Dial()
    ) -> None:
        _refuse_outside_simulation()
        self.worker = worker
        self.clock = clock
        self.default = _as_dial(default)
        self.rooms: dict[str, FakeRoom] = {}
        #: Numbers a SIP request was made for, in order. The phone rang this often.
        self.sip_requests: list[str] = []
        self._scripts: defaultdict[str, deque[Dial]] = defaultdict(deque)
        self._workers: dict[str, Worker] = {}
        self._ids = itertools.count(1)

    # -- scripting ---------------------------------------------------------

    def script(self, phone: str, *dials: Dial | Outcome) -> None:
        """Outcomes of the next dials to ``phone``, in order; then ``default``."""
        self._scripts[phone].extend(_as_dial(d) for d in dials)

    def staff(self, call_id: str, worker: Worker) -> None:
        """The worker for one call, instead of the shared one."""
        self._workers[call_id] = worker

    def room_for(self, call_id: str) -> FakeRoom | None:
        return next((r for r in self.rooms.values() if r.plan.call_id == call_id), None)

    # -- room API ----------------------------------------------------------

    async def hangup(self, room_name: str) -> None:
        """Delete a room. Idempotent. Stops a ringing phone and kills the worker."""
        room = self.rooms.pop(room_name, None)
        if room is None:
            return
        room.deleted.set()
        if room.worker is not None and not room.worker.done():
            room.worker.cancel()
            await asyncio.gather(room.worker, return_exceptions=True)

    # -- DialBackend -------------------------------------------------------

    async def place_call(
        self, permit: DialPermit, plan: CallPlan, journal: AttemptJournal
    ) -> DispatchResult:
        """The journalled dial. ``real_io`` lets a database journal run in virtual time."""
        _refuse_outside_simulation()
        queued = self._scripts[plan.phone]
        dial = queued[0] if queued else self.default

        with real_io():
            consumed = await journal.consume_permit(permit)  # 1
        if not consumed:
            raise DialAborted(f"call {plan.call_id}: permit not consumable (replay, cancel or lost lease)")
        if queued:
            queued.popleft()

        if dial.outcome is Outcome.DISPATCH_ERROR:
            with real_io():
                await journal.mark_abandoned("dispatch_failed")
            raise TelephonyError(f"call {plan.call_id}: simulated dispatch failure")
        room = self._dispatch(plan)
        result = DispatchResult(room_name=room.name, call_id=plan.call_id, dispatch_id=room.dispatch_id)
        with real_io():
            await journal.record_dispatch(room.dispatch_id, room.name)  # 2
            wanted = await journal.still_wanted()  # 3
        if not wanted:
            await self.hangup(room.name)
            with real_io():
                await journal.mark_abandoned("cancelled")
            return result

        with real_io():
            await journal.mark_sip_requested()  # 4
        self.sip_requests.append(plan.phone)
        result.sip_call_id = f"SCL_sim_{next(self._ids)}"
        code = await self._ring(room, dial, journal)  # 5
        answered = code == 200
        if answered:
            virtual = current_virtual_loop() is not None
            room.answered_at = (LoopClock() if virtual else self.clock or system_clock).now()
            room.answered.set()
        with real_io():
            await journal.record_sip_outcome(
                answered=answered,
                sip_call_id=result.sip_call_id,
                call_status=call_status_for(code),
                sip_status_code=code,
            )
        if not answered:
            await self.hangup(room.name)
        logger.info("call %s: simulated dial to %s -> %s", plan.call_id, plan.phone, code)
        return result

    def _dispatch(self, plan: CallPlan) -> FakeRoom:
        number = next(self._ids)
        room = FakeRoom(name=f"call-{plan.call_id[:12]}", plan=plan, dispatch_id=f"AD_sim_{number}")
        if room.name in self.rooms:
            raise TelephonyError(f"room {room.name} already exists: call ids must differ in 12 characters")
        self.rooms[room.name] = room
        worker = self._workers.pop(plan.call_id, self.worker)
        if worker is not None:
            room.worker = asyncio.ensure_future(worker(room))
        return room

    async def _ring(self, room: FakeRoom, dial: Dial, journal: AttemptJournal) -> int:
        """Ring until the outcome, a cancelled brief or a deleted room."""

        async def stopped() -> bool:
            if not room.deleted.is_set():
                with real_io():
                    if not await journal.still_wanted():
                        await self.hangup(room.name)
            return room.deleted.is_set()

        left = dial.rings_for
        if (loop := current_virtual_loop()) is not None:
            rings_until = loop.time() + left
            while (left := rings_until - loop.time()) > 1e-6:
                try:
                    await asyncio.wait_for(room.deleted.wait(), min(left, CANCEL_POLL_S))
                except asyncio.TimeoutError:
                    pass
                if await stopped():
                    break
        elif (advance := getattr(self.clock, "advance", None)) is not None:
            advance(left)
        return _CANCELLED_WHILE_RINGING if await stopped() else _SIP_CODES[dial.outcome]


def _as_dial(dial: Dial | Outcome) -> Dial:
    return dial if isinstance(dial, Dial) else Dial(dial)


@contextmanager
def fake_telephony(
    *, worker: Worker | None = None, clock: Clock | None = None, default: Dial | Outcome = Dial()
) -> Iterator[FakeTelephony]:
    """Register a :class:`FakeTelephony` as the ``fake`` backend for the block."""
    backend = FakeTelephony(worker=worker, clock=clock, default=default)
    previous = telephony._backends.get("fake")
    telephony.register_dial_backend("fake", backend)
    try:
        yield backend
    finally:
        if previous is None:
            telephony._backends.pop("fake", None)
        else:
            telephony.register_dial_backend("fake", previous)
