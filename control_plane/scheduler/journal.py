"""The dial journal on ``brief_attempts`` (ARCHITECTURE §5.2).

Every method is one short transaction that locks the call, its attempt and its
brief, looks at them again, and only then writes. So a cancel, a worker's report
and the reconciler are each entirely before or entirely after a step, never in
the middle of it.
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs import lifecycle, settle
from control_plane.compliance.permit import DialPermit
from control_plane.compliance.words import OTHER
from control_plane.db.models import BriefAttempt, Call, CallBrief
from control_plane.db.session import session_scope
from control_plane.services.telephony import DialAborted
from control_plane.tenancy.queries import get_scoped
from control_plane.tenancy.scope import with_scope
from core.briefs.contract import AttemptState, BriefStatus, can_advance_attempt
from core.config.enums import CallStatus, FinalSource
from core.utils.clock import Clock, system_clock

logger = logging.getLogger(__name__)


class DatabaseJournal:
    """An :class:`~control_plane.compliance.permit.AttemptJournal` for one attempt.

    ``owner`` is the dialer holding the attempt's lease. An attempt without a
    ``call_id`` row cannot be journalled; the claim writes both together.
    """

    def __init__(
        self, *, workspace_id: str, call_id: str, attempt_id: str, owner: str, clock: Clock = system_clock
    ) -> None:
        self.workspace_id = workspace_id
        self.call_id = call_id
        self.attempt_id = attempt_id
        self.owner = owner
        self.clock = clock

    @asynccontextmanager
    async def _rows(self) -> AsyncIterator[tuple[AsyncSession, Call, BriefAttempt, CallBrief | None]]:
        with with_scope(self.workspace_id):
            async with session_scope() as session:
                call, attempt, brief = await lifecycle.lock_call(session, self.call_id)
                if call is None or attempt is None or attempt.id != self.attempt_id:
                    raise DialAborted(f"call {self.call_id}: attempt {self.attempt_id} is gone")
                yield session, call, attempt, brief

    def _may_advance(
        self, call: Call, attempt: BriefAttempt, brief: CallBrief | None, target: AttemptState
    ) -> bool:
        """Still ours, at the right step, and still wanted."""
        return (
            attempt.lease_owner == self.owner
            and can_advance_attempt(attempt.state, target)
            and lifecycle.is_wanted(call, brief)
            and (brief is None or brief.status == BriefStatus.DIALING)
        )

    async def consume_permit(self, permit: DialPermit) -> bool:
        async with self._rows() as (_, call, attempt, brief):
            now = self.clock.now()
            if (
                attempt.permit_used_at is not None
                or not attempt.permit_nonce
                or attempt.permit_nonce != permit.nonce
                or permit.attempt_id != attempt.id
                or permit.call_id != call.id
                or attempt.lease_until is None
                or attempt.lease_until <= now
                or not self._may_advance(call, attempt, brief, AttemptState.DISPATCHING)
            ):
                return False
            attempt.permit_used_at = now
            attempt.state = AttemptState.DISPATCHING
            return True

    async def record_dispatch(self, dispatch_id: str | None, room_name: str) -> None:
        async with self._rows() as (_, call, attempt, __):
            # Only the state matters here: if the call is no longer wanted,
            # still_wanted() says so next and the room is deleted.
            if attempt.lease_owner != self.owner or not can_advance_attempt(
                attempt.state, AttemptState.DISPATCHED
            ):
                raise DialAborted(f"call {call.id}: the attempt was taken over while dispatching")
            attempt.state = AttemptState.DISPATCHED
            attempt.dispatch_id = dispatch_id
            call.room_name = room_name

    async def still_wanted(self) -> bool:
        """Read without locks: it is also polled while the phone rings."""
        with with_scope(self.workspace_id):
            async with session_scope() as session:
                call = await get_scoped(session, Call, self.call_id)
                if call is None:
                    return False
                brief = await get_scoped(session, CallBrief, call.brief_id) if call.brief_id else None
                return lifecycle.is_wanted(call, brief)

    async def mark_sip_requested(self) -> None:
        async with self._rows() as (_, call, attempt, brief):
            if not self._may_advance(call, attempt, brief, AttemptState.SIP_REQUESTED):
                raise DialAborted(f"call {call.id}: no longer wanted")
            attempt.state = AttemptState.SIP_REQUESTED
            attempt.sip_requested_at = self.clock.now()

    async def mark_abandoned(self, reason: str) -> None:
        """Nothing was dialled. Does nothing once the phone may have rung, or when
        another dialer owns the attempt."""
        async with self._rows() as (session, call, attempt, _):
            if attempt.lease_owner != self.owner or not can_advance_attempt(
                attempt.state, AttemptState.ABANDONED
            ):
                return
            await abandon(session, call, attempt, reason, clock=self.clock)

    async def record_sip_outcome(
        self,
        *,
        answered: bool,
        sip_call_id: str | None,
        call_status: str,
        sip_status_code: int | None,
    ) -> None:
        now = self.clock.now()  # when the response came
        with with_scope(self.workspace_id):
            async with session_scope() as session:
                if answered:
                    await lifecycle.mark_answered(
                        session, self.call_id, at=now, sip_call_id=sip_call_id, sip_status_code=sip_status_code
                    )
                    return
                call, attempt, _ = await lifecycle.lock_call(session, self.call_id)
                if attempt is not None and attempt.state == AttemptState.ANSWERED:
                    # The worker heard somebody. Its report says how the call ended.
                    logger.error("call %s: SIP %s after it was answered", self.call_id, sip_status_code)
                    return
                if call is not None and attempt is not None and settle.was_refused(
                    call, attempt, sip_status_code, at=now
                ):
                    attempt.refused_at = now
                    await session.flush()
                await lifecycle.finalise(
                    session,
                    self.call_id,
                    source=FinalSource.RECONCILED,
                    status=call_status,
                    sip_status_code=sip_status_code,
                    sip_call_id=sip_call_id,
                    ended_reason=call_status,
                    now=now,
                )


async def abandon(
    session: AsyncSession, call: Call, attempt: BriefAttempt, reason: str, *, clock: Clock
) -> None:
    """End an attempt that certainly did not dial, and its call. Rows must be locked."""
    attempt.state = AttemptState.ABANDONED
    attempt.error = reason
    attempt.lease_until = None
    attempt.ended_at = clock.now()
    await lifecycle.finalise(
        session,
        call.id,
        source=FinalSource.RECONCILED,
        status=CallStatus.FAILED,
        ended_reason=reason,
        error="The call was cancelled." if reason == "cancelled" else OTHER,
        now=clock.now(),
    )
