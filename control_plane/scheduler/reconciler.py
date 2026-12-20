"""Settles calls nobody will report on any more (ARCHITECTURE §5.3).

The journal decides, never the room: a missing room does not prove that the
phone did not ring. A worker that still sends heartbeats keeps its room, even if
its ``started`` report was lost.

===========================  ==============================================
What is found                What happens
===========================  ==============================================
claimed / dispatching /      Nothing was dialled. Delete the room, abandon
dispatched, lease expired    the attempt.
sip_requested, silent for    It may have rung: ``unknown``. Counts as an
10 minutes, no room          attempt and is never dialled again.
A live call without a        The worker died: failed, ``worker_lost``.
heartbeat, and no room
A live call 30 s past its    The same, and the room is deleted whatever else
longest duration             is known: nothing is booked for more.
Queued or scheduled, with    Failed, ``expired``. Nothing would dial it.
no brief that is waiting
Cancelled, but the room      The room is deleted again: the first try may
is not known to be gone      have failed, and the worker still talks.
A live brief whose call      Settled: the report it waited for (the SIP
ended a while ago            code, the analysis) is not coming.
Queued and never claimed     Failed, ``expired``.
Ended, its analysis pending  The job died: the analysis failed, and the brief
without a job to do it       is completed without one.
===========================  ==============================================

What happens to the brief - another attempt, or the end - is decided where the
call ends (``briefs/settle.py``). It also covers calls with no attempt: browser and inbound calls, and whatever a
control-plane outage before this version left in progress. A later report from
the worker still replaces anything written here.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections.abc import Coroutine
from datetime import datetime, timedelta
from typing import Any, Protocol

from sqlalchemy import and_, func, or_, select
from sqlalchemy.orm import aliased

from control_plane.briefs import analysis, lifecycle
from control_plane.compliance.words import why_not
from control_plane.db.models import BriefAttempt, Call, CallBrief, Job
from control_plane.db.session import session_scope
from control_plane.scheduler.dialer import GRACE_LAUNCHED_S
from control_plane.scheduler.journal import abandon
from control_plane.services.telephony import build_room_name, telephony
from control_plane.tenancy.scope import system_scope, with_scope
from core.briefs.contract import AttemptState, BriefStatus
from core.config.enums import AnalysisStatus, CallDirection, CallStatus, FinalSource, JobStatus
from core.config.settings import get_settings
from core.utils.clock import Clock, system_clock

logger = logging.getLogger(__name__)

later = aliased(BriefAttempt)
#: Rooms of settled calls that LiveKit did not delete, and since when. In memory: after
#: a restart, LiveKit's own limits (empty room, longest call) have to do.
_left_over: dict[str, float] = {}

#: The worker sends a heartbeat every 30 s.
HEARTBEAT_STALE_S = 90.0
#: For calls that never sent one: a worker that died early, or an old one.
SILENT_S = 600.0
#: Past its longest duration by this much, a call is over and its room goes: the
#: worker would have ended it in time. Nothing else ends a browser or an inbound
#: call whose worker died. With the loop's 30 s it runs on for a minute at most.
OVERDUE_GRACE_S = 30.0
#: How long a brief waits for the SIP code or the analysis after its call.
DECISION_S = 600.0
BATCH = 100
#: Rooms of cancelled calls deleted in one pass, all at the same time.
HANGUPS = 20
#: How long one answer of LiveKit may take, and all of a pass together.
ROOM_S, ROOMS_S = 5.0, 30.0
LEFT_OVER_S = 3600.0

_UNDIALLED = (AttemptState.CLAIMED, AttemptState.DISPATCHING, AttemptState.DISPATCHED)
_LIVE = (CallStatus.DIALING, CallStatus.RINGING, CallStatus.IN_PROGRESS, CallStatus.CANCELED)


class Rooms(Protocol):
    async def room_exists(self, room_name: str) -> bool | None: ...
    async def hangup(self, room_name: str) -> bool: ...


class _Hurried:
    """Asks ``rooms``, but waits ``budget_s`` in all and ``ROOM_S`` for one answer.

    LiveKit may be away, with a hundred calls to look at. Without an answer the
    room counts as not known to be gone, and the next pass asks again.
    """

    def __init__(self, rooms: Rooms, budget_s: float) -> None:
        self.rooms = rooms
        self.left = budget_s

    async def room_exists(self, room_name: str) -> bool | None:
        return await self._ask(self.rooms.room_exists(room_name), None)

    async def hangup(self, room_name: str) -> bool:
        return await self._ask(self.rooms.hangup(room_name), False)

    async def _ask(self, answer: Coroutine[Any, Any, Any], otherwise: bool | None) -> Any:
        started = time.monotonic()
        try:
            return await asyncio.wait_for(answer, max(min(self.left, ROOM_S), 0.0))
        except TimeoutError:
            return otherwise
        finally:
            self.left -= time.monotonic() - started


async def reconcile_once(*, rooms: Rooms = telephony, clock: Clock = system_clock) -> int:
    """Settle every call that is due. Returns how many were. Safe to run in parallel."""
    now = clock.now()
    with system_scope("scheduler.reconcile"):
        async with session_scope() as session:
            found = (await session.execute(_stale(now))).all()
    settled, hurried = 0, _Hurried(rooms, ROOMS_S)
    earlier = random.sample(list(_left_over), min(len(_left_over), HANGUPS))
    for call_id, workspace_id in found:
        try:
            with with_scope(workspace_id):
                settled += await _settle(call_id, hurried, clock)
        except Exception:  # noqa: BLE001 - one bad row must not stop the others
            logger.exception("could not reconcile call %s", call_id)
    await _hang_up_rest(rooms, clock, earlier)
    return settled + await _finish_analyses() + await _settle_briefs(now)


async def _hang_up_rest(rooms: Rooms, clock: Clock, earlier: list[str]) -> None:
    """Rooms of cancelled calls, and those that ``earlier`` passes could not delete.
    A few at a time and in no order: one that always fails never keeps others waiting."""
    with system_scope("scheduler.reconcile"):
        async with session_scope() as session:
            calls = (
                await session.execute(
                    select(Call.id, Call.room_name)
                    .where(Call.final_source == FinalSource.NONE, Call.status == CallStatus.CANCELED)
                    .order_by(func.random())
                    .limit(HANGUPS)
                )
            ).all()
    for room, since in list(_left_over.items()):
        if clock.monotonic() - since > LEFT_OVER_S:
            del _left_over[room]
    names = [*earlier, *(room or build_room_name(call_id) for call_id, room in calls)]
    hurried = [_Hurried(rooms, ROOM_S).hangup(name) for name in names]
    for name, gone in zip(names, await asyncio.gather(*hurried, return_exceptions=True)):
        if isinstance(gone, Exception):
            logger.error("could not delete a room: %s", type(gone).__name__)
        elif gone is not False:
            _left_over.pop(name, None)


async def _finish_analyses() -> int:
    """Calls waiting for an analysis nobody will do any more.

    The job is enqueued in the transaction that makes the analysis pending, so
    one without a live job has lost it.
    """
    alive = select(Job.id).where(
        Job.idempotency_key
        == func.concat(Call.workspace_id, ":analyze:", Call.id, ":", Call.analysis_rev),
        Job.status.in_((JobStatus.QUEUED, JobStatus.RUNNING)),
    )
    with system_scope("scheduler.reconcile"):
        async with session_scope() as session:
            found = (
                await session.execute(
                    select(Call.id, Call.workspace_id, Call.analysis_rev)
                    .where(Call.analysis_status == AnalysisStatus.PENDING, ~alive.exists())
                    .order_by(Call.finalised_at)
                    .limit(BATCH)
                )
            ).all()
    done = 0
    for call_id, workspace_id, rev in found:
        try:
            with with_scope(workspace_id):
                done += await analysis.give_up(call_id, rev)
        except Exception:  # noqa: BLE001 - one bad row must not stop the others
            logger.exception("could not finish the analysis of call %s", call_id)
    return done


def _longest():
    """SQL: how long the call was allowed to last, in seconds."""
    return func.coalesce(
        Call.call_metadata["plan"]["max_duration_s"].as_float(), float(get_settings().max_call_seconds)
    )


async def _settle_briefs(now: datetime) -> int:
    with system_scope("scheduler.reconcile"):
        async with session_scope() as session:
            found = (
                await session.execute(
                    select(Call.id, Call.workspace_id)
                    .join(CallBrief, CallBrief.id == Call.brief_id)
                    .outerjoin(BriefAttempt, BriefAttempt.id == Call.attempt_id)
                    .where(
                        CallBrief.status.in_((BriefStatus.DIALING, BriefStatus.IN_PROGRESS)),
                        Call.final_source != FinalSource.NONE,
                        Call.finalised_at < now - timedelta(seconds=DECISION_S),
                        # Only its last call speaks for a brief.
                        ~select(later.id)
                        .where(
                            later.brief_id == CallBrief.id,
                            later.attempt_no > func.coalesce(BriefAttempt.attempt_no, 0),
                        )
                        .exists(),
                    )
                    .order_by(Call.finalised_at)
                    .limit(BATCH)
                )
            ).all()
    settled = 0
    for call_id, workspace_id in found:
        try:
            with with_scope(workspace_id):
                async with session_scope() as session:
                    settled += await lifecycle.settle_overdue(session, call_id, now=now)
        except Exception:  # noqa: BLE001
            logger.exception("could not settle the brief of call %s", call_id)
    return settled


def _stale(now: datetime):
    def before(seconds: float) -> datetime:
        return now - timedelta(seconds=seconds)

    silent = or_(
        Call.last_heartbeat_at < before(HEARTBEAT_STALE_S),
        and_(
            Call.last_heartbeat_at.is_(None),
            func.coalesce(Call.started_at, Call.created_at) < before(SILENT_S),
        ),
    )
    return (
        select(Call.id, Call.workspace_id)
        .outerjoin(BriefAttempt, BriefAttempt.id == Call.attempt_id)
        .outerjoin(CallBrief, CallBrief.id == Call.brief_id)
        .where(
            Call.final_source == FinalSource.NONE,
            or_(
                and_(BriefAttempt.state.in_(_UNDIALLED), BriefAttempt.lease_until < now),
                and_(
                    BriefAttempt.state == AttemptState.SIP_REQUESTED,
                    BriefAttempt.sip_requested_at < before(SILENT_S),
                    silent,
                ),
                and_(
                    or_(
                        BriefAttempt.state.is_(None),
                        BriefAttempt.state.not_in((*_UNDIALLED, AttemptState.SIP_REQUESTED)),
                    ),
                    Call.status.in_(_LIVE),
                    silent,
                ),
                and_(
                    Call.status == CallStatus.IN_PROGRESS,
                    func.coalesce(Call.answered_at, Call.started_at)
                    + func.make_interval(0, 0, 0, 0, 0, 0, _longest())
                    < before(OVERDUE_GRACE_S),
                ),
                and_(
                    Call.attempt_id.is_(None),
                    Call.status.in_((CallStatus.QUEUED, CallStatus.SCHEDULED)),
                    func.coalesce(Call.scheduled_at, Call.created_at) < before(GRACE_LAUNCHED_S + SILENT_S),
                    # The dialer gives up on those that still have one.
                    or_(CallBrief.id.is_(None), CallBrief.status != BriefStatus.SCHEDULED),
                ),
            ),
        )
        .order_by(func.coalesce(Call.last_heartbeat_at, Call.started_at, Call.created_at))
        .limit(BATCH)
    )


async def _settle(call_id: str, rooms: Rooms, clock: Clock) -> bool:
    """Look at LiveKit first, outside any transaction, then decide under the lock."""
    async with session_scope() as session:
        call, attempt, _ = await lifecycle.lock_call(session, call_id)
        if call is None:
            return False
        seen = _fingerprint(call, attempt)
        room = call.room_name or build_room_name(call.id)
        undialled = attempt is not None and attempt.state in _UNDIALLED
        queued = attempt is None and call.status in (CallStatus.QUEUED, CallStatus.SCHEDULED)
        in_progress = call.status == CallStatus.IN_PROGRESS
        since = (call.answered_at if in_progress else None) or call.started_at or call.created_at
        plan = (call.call_metadata or {}).get("plan") or {}
        longest = float(plan.get("max_duration_s") or get_settings().max_call_seconds)
        beat_at = call.last_heartbeat_at
        beating = call.last_heartbeat_at is not None and (
            clock.now() - call.last_heartbeat_at <= timedelta(seconds=HEARTBEAT_STALE_S)
        )
    overdue = clock.now() - since > timedelta(seconds=longest + OVERDUE_GRACE_S)
    exists: bool | None = False
    if not undialled and not queued:
        if beating and not (overdue and in_progress):
            return False
        exists = await rooms.room_exists(room)
        waiting_for_sip = attempt is not None and attempt.state == AttemptState.SIP_REQUESTED
        if not overdue and (exists or (exists is None and not waiting_for_sip)):
            # Somebody may still be talking, or LiveKit could not say.
            return False

    now = clock.now()
    # A room that is still there was paid for until now. Without one, it ended at the
    # last heartbeat; if that is not known either, when its time was up.
    ended_at = now if exists else min(now, since + timedelta(seconds=longest + OVERDUE_GRACE_S))
    if exists is False:
        ended_at = beat_at or ended_at
    async with session_scope() as session:
        call, attempt, _ = await lifecycle.lock_call(session, call_id)
        if call is None or _fingerprint(call, attempt) != seen:
            return False  # a report or a heartbeat arrived meanwhile
        if undialled:
            await abandon(session, call, attempt, "dialer_lost", clock=clock)
        elif queued:
            await _end(session, call, CallStatus.FAILED, "expired", now)
        elif call.status == CallStatus.IN_PROGRESS:
            await _end(session, call, CallStatus.FAILED, lifecycle.WORKER_LOST, now, ended_at=ended_at)
        else:
            await _end(session, call, CallStatus.FAILED, lifecycle.UNKNOWN_OUTCOME, now)
        logger.warning("call %s reconciled: %s (%s)", call.id, call.status, call.ended_reason)
    # Afterwards: a dialer that is alive after all has lost the attempt by now.
    if not queued and await rooms.hangup(room) is False:
        _left_over[room] = clock.monotonic()
    return True


def _fingerprint(call: Call, attempt: BriefAttempt | None) -> tuple:
    return (
        call.final_source,
        call.status,
        call.last_heartbeat_at,
        attempt and attempt.state,
        attempt and attempt.lease_until,
    )


async def _end(
    session, call: Call, status: CallStatus, reason: str, now: datetime, *, ended_at: datetime | None = None
) -> None:
    if call.direction == CallDirection.WEB and call.status == CallStatus.QUEUED:
        # The browser never connected, so there was no call.
        status, reason = CallStatus.CANCELED, "never_connected"
    await lifecycle.finalise(
        session,
        call.id,
        source=FinalSource.RECONCILED,
        status=status,
        ended_reason=reason,
        error={
            "expired": why_not(("MISSED",)),
            lifecycle.WORKER_LOST: "The connection to this call was lost.",
            lifecycle.UNKNOWN_OUTCOME: "It is not known how this call went.",
        }.get(reason),
        ended_at=ended_at or call.last_heartbeat_at,
        now=now,
    )
