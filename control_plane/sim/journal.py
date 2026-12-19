"""An in-memory :class:`AttemptJournal`, and a wrapper that crashes any journal.

:class:`MemoryJournal` mirrors one ``brief_attempts`` row. It is strict: a step
out of order raises :class:`JournalViolation` instead of being recorded, so a
dialer that skips or repeats a step fails its test.

:class:`CrashingJournal` kills the dialer immediately before or after any step.
It wraps whatever journal it is given, so the database journal of W0-3/F2 runs
through the same crash points.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal, get_args

from control_plane.compliance.permit import AttemptJournal, DialPermit
from core.briefs.contract import AttemptState, can_advance_attempt
from core.utils.clock import Clock, system_clock

Step = Literal[
    "consume_permit",
    "record_dispatch",
    "still_wanted",
    "mark_sip_requested",
    "record_sip_outcome",
]
JOURNAL_STEPS: tuple[Step, ...] = get_args(Step)
#: Every place the dialer can die, in execution order. ``before:record_dispatch``
#: means the room exists but is not journalled; ``before:record_sip_outcome``
#: means the phone rang and nobody wrote down what happened.
CRASH_POINTS: tuple[str, ...] = tuple(f"{when}:{step}" for step in JOURNAL_STEPS for when in ("before", "after"))


class SimulatedCrash(BaseException):
    """The dialer process died here.

    Not an ``Exception`` on purpose: a killed process runs no error handling,
    so ``except Exception`` in the code under test must not see it.
    """


class JournalViolation(AssertionError):
    """The dialer broke the order fixed by ARCHITECTURE §5.2."""


class MemoryJournal:
    """One attempt. Field names match ``brief_attempts``."""

    def __init__(self, attempt_id: str | None, permit_nonce: str, *, clock: Clock = system_clock) -> None:
        self.attempt_id = attempt_id
        self.permit_nonce = permit_nonce
        self.clock = clock
        self.state = AttemptState.CLAIMED
        self.permit_used_at: datetime | None = None
        self.dispatch_id: str | None = None
        self.room_name: str | None = None
        self.sip_requested_at: datetime | None = None
        self.sip_call_id: str | None = None
        self.call_status: str | None = None
        self.sip_status_code: int | None = None
        self.error: str | None = None
        #: Set by :meth:`cancel`, like ``call_briefs.cancelled_at``.
        self.cancelled_at: datetime | None = None
        #: False once another worker took the lease over.
        self.lease_held = True
        #: Every call made on this journal, in order.
        self.steps: list[str] = []

    @classmethod
    def for_permit(cls, permit: DialPermit, *, clock: Clock = system_clock) -> MemoryJournal:
        return cls(permit.attempt_id, permit.nonce, clock=clock)

    def cancel(self) -> None:
        self.cancelled_at = self.clock.now()

    def worker_report(self, call_status: str, *, sip_status_code: int | None = None) -> None:
        """The worker's own report: ``answered``, then how the call ended.

        It may beat the dialer's. Whichever outcome arrives first wins (§5.2).
        """
        answered = call_status == "answered"
        target = AttemptState.ANSWERED if answered else AttemptState.ENDED
        if self.state in (AttemptState.ENDED, target):
            return
        was_answered = self.state is AttemptState.ANSWERED
        self._advance(target)
        if not was_answered:
            self.call_status, self.sip_status_code = call_status, sip_status_code

    def _advance(self, target: AttemptState) -> None:
        if not can_advance_attempt(self.state, target):
            raise JournalViolation(f"{self.state} -> {target} is not a legal journal move")
        self.state = target

    # -- AttemptJournal ----------------------------------------------------

    async def consume_permit(self, permit: DialPermit) -> bool:
        self.steps.append("consume_permit")
        # No await between test and set: atomic, like the single UPDATE it models.
        if (
            self.permit_used_at is not None
            or permit.nonce != self.permit_nonce
            or permit.attempt_id != self.attempt_id
            or self.state is not AttemptState.CLAIMED
            or self.cancelled_at is not None
            or not self.lease_held
        ):
            return False
        self.permit_used_at = self.clock.now()
        self._advance(AttemptState.DISPATCHING)
        return True

    async def record_dispatch(self, dispatch_id: str | None, room_name: str) -> None:
        self.steps.append("record_dispatch")
        self._advance(AttemptState.DISPATCHED)
        self.dispatch_id, self.room_name = dispatch_id, room_name

    async def still_wanted(self) -> bool:
        # While the phone rings this is a poll for a cancel (§5.4), not a step.
        if self.state is not AttemptState.SIP_REQUESTED:
            self.steps.append("still_wanted")
        return self.cancelled_at is None

    async def mark_abandoned(self, reason: str) -> None:
        self.steps.append("mark_abandoned")
        self._advance(AttemptState.ABANDONED)
        self.error = reason

    async def mark_sip_requested(self) -> None:
        if self.steps[-1:] != ["still_wanted"]:
            raise JournalViolation("still_wanted() must be checked right before the SIP request")
        self.steps.append("mark_sip_requested")
        self._advance(AttemptState.SIP_REQUESTED)
        self.sip_requested_at = self.clock.now()

    async def record_sip_outcome(
        self, *, answered: bool, sip_call_id: str | None, call_status: str, sip_status_code: int | None
    ) -> None:
        if "record_sip_outcome" in self.steps:
            raise JournalViolation("the dialer recorded the SIP outcome twice")
        self.steps.append("record_sip_outcome")
        if self.state in (AttemptState.ANSWERED, AttemptState.ENDED):
            return  # the worker reported first
        self._advance(AttemptState.ANSWERED if answered else AttemptState.ENDED)
        self.sip_call_id = sip_call_id
        self.call_status = call_status
        self.sip_status_code = sip_status_code


class CrashingJournal:
    """Delegates to ``inner`` and raises :class:`SimulatedCrash` at ``point``."""

    def __init__(self, inner: AttemptJournal, point: str) -> None:
        if point not in CRASH_POINTS:
            raise ValueError(f"unknown crash point {point!r}; expected one of {CRASH_POINTS}")
        self.inner = inner
        self.point = point

    async def _step(self, name: Step, *args: Any, **kwargs: Any) -> Any:
        if self.point == f"before:{name}":
            raise SimulatedCrash(self.point)
        result = await getattr(self.inner, name)(*args, **kwargs)
        if self.point == f"after:{name}":
            raise SimulatedCrash(self.point)
        return result

    async def consume_permit(self, permit: DialPermit) -> bool:
        return await self._step("consume_permit", permit)

    async def record_dispatch(self, dispatch_id: str | None, room_name: str) -> None:
        await self._step("record_dispatch", dispatch_id, room_name)

    async def still_wanted(self) -> bool:
        return await self._step("still_wanted")

    async def mark_sip_requested(self) -> None:
        await self._step("mark_sip_requested")

    async def record_sip_outcome(self, **outcome: Any) -> None:
        await self._step("record_sip_outcome", **outcome)

    async def mark_abandoned(self, reason: str) -> None:
        await self.inner.mark_abandoned(reason)
