"""Lines in use, and the admission of calls that are not dialled: browser and inbound (§6.7).

Budgets are in :mod:`control_plane.metering.pools`, the kill switch and the spike
breaker in :mod:`control_plane.metering.brakes`; ``MeteredLLM`` shares both.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.compliance.audit import record_decision
from control_plane.db.locks import lock_lines
from control_plane.db.models import BriefAttempt, Call, UsageLedger, User, Workspace
from control_plane.metering import brakes, pools
from control_plane.security import ratelimit
from control_plane.tenancy.platform import platform_read
from control_plane.tenancy.queries import get_scoped
from control_plane.tenancy.scope import require_tenant_scope
from core.briefs.contract import AttemptState
from core.config.enums import CallDirection, CallStatus, FinalSource, TrustLevel, UsageCategory, UsagePool, UsageSourceKind
from core.config.settings import get_settings

logger = logging.getLogger(__name__)

#: A call with less budget than this left is not worth making.
MIN_CALL_S = 60

#: An attempt in one of these holds a line, or is about to.
LIVE_ATTEMPTS = (
    AttemptState.CLAIMED,
    AttemptState.DISPATCHING,
    AttemptState.DISPATCHED,
    AttemptState.SIP_REQUESTED,
    AttemptState.ANSWERED,
)


# --------------------------------------------------------------------------- #
#  Concurrency
# --------------------------------------------------------------------------- #


def is_live():
    """SQL: this call (outer-joined to its attempt) holds a line right now."""
    return or_(
        BriefAttempt.state.in_(LIVE_ATTEMPTS),
        and_(
            Call.attempt_id.is_(None),
            Call.status.in_((CallStatus.DIALING, CallStatus.RINGING, CallStatus.IN_PROGRESS)),
            Call.ended_at.is_(None),
            Call.final_source == FinalSource.NONE,
        ),
    )


@dataclass(frozen=True)
class Lines:
    """Calls in progress, without the one being decided about."""

    total: int = 0
    #: To somebody else than the user.
    others: int = 0
    workspace_self: int = 0
    workspace_others: int = 0


async def lines_in_use(session: AsyncSession, *, workspace_id: str, call_id: str) -> Lines:
    # At most MAX_CONCURRENT_CALLS rows, so they are counted here.
    with platform_read():
        rows = (
            await session.execute(
                select(Call.workspace_id, Call.attempt_id, BriefAttempt.effective_purpose)
                .outerjoin(BriefAttempt, BriefAttempt.id == Call.attempt_id)
                .where(is_live(), Call.id != call_id)
            )
        ).all()
    total = others = mine = mine_others = 0
    for owner, attempt_id, purpose in rows:
        to_self = purpose == "personal_self"
        total += 1
        others += not to_self
        # Browser and inbound calls use a line but are not calls the workspace placed.
        if owner == workspace_id and attempt_id is not None:
            mine += to_self
            mine_others += not to_self
    return Lines(total, others, mine, mine_others)


def lines_full(lines: Lines, *, to_self: bool) -> bool:
    """Is the platform out of lines? Some are kept for people's calls to themselves."""
    settings = get_settings()
    ceiling = settings.max_concurrent_calls
    for_others = ceiling * (100 - settings.personal_reserve_pct) / 100
    return lines.total >= ceiling or (not to_self and lines.others >= for_others)


async def line_free(session: AsyncSession, *, workspace_id: str, call_id: str) -> bool:
    """For a browser or inbound call. Final only under the global lock."""
    return not lines_full(await lines_in_use(session, workspace_id=workspace_id, call_id=call_id), to_self=False)


# --------------------------------------------------------------------------- #
#  Browser and inbound calls
# --------------------------------------------------------------------------- #


def web_calls_per_day() -> int:
    """For a sandbox workspace; an approved one is limited by its budget."""
    return int(pools.limit(get_settings().web_daily_calls))


def calls_per_day() -> int:
    """Phone calls of the whole platform."""
    return int(pools.limit(get_settings().global_daily_calls))


@dataclass(frozen=True)
class Admission:
    """Whether a call that nobody dials may start. Commit either way: a refusal is
    on record too, and may have tripped the spike breaker."""

    #: How long it may last. 0: refused.
    seconds: int
    reason: str = ""

    def __bool__(self) -> bool:
        return self.seconds > 0


async def active_workspace(session: AsyncSession, workspace_id: str) -> Workspace | None:
    """The workspace, unless it or its owner is suspended."""
    workspace = (
        await session.execute(select(Workspace).where(Workspace.id == workspace_id))
    ).scalar_one_or_none()
    if (
        workspace is None
        or not workspace.is_active
        or workspace.trust_level not in (TrustLevel.SANDBOX, TrustLevel.APPROVED)
    ):
        return None
    if workspace.owner_user_id:
        with platform_read():
            active = (
                await session.execute(select(User.is_active).where(User.id == workspace.owner_user_id))
            ).scalar_one_or_none()
        if not active:
            return None
    return workspace


async def admit(
    session: AsyncSession, *, call_id: str, direction: CallDirection, seconds: int, now: datetime,
    caller: str | None = None,
) -> Admission:
    """Decide and book a browser or an inbound call, which no dial gate sees.

    Needs the workspace's scope, and no row lock held: it takes the global lock.
    What goes wrong in the checks is a refusal.
    """
    workspace_id = require_tenant_scope().workspace_id
    await session.flush()
    await lock_lines(session)
    try:
        async with session.begin_nested():
            admission = await _admit(
                session, workspace_id, call_id=call_id, direction=direction, seconds=seconds, now=now
            )
    except Exception:  # noqa: BLE001
        logger.exception("call %s: could not decide whether to admit it", call_id)
        admission = Admission(0, "GATE_ERROR")
    await record_decision(
        session, workspace_id=workspace_id, kind=str(direction), verdict="allow" if admission else "block",
        phone=(caller or "browser")[:32], purpose=None, reasons=[] if admission else [admission.reason],
        exempt=False, checks=[{"check": "admission", "max_duration_s": admission.seconds}],
        actor=f"system:{direction}", call_id=call_id, occurred_at=now,
    )
    if admission:
        await brakes.warn_lifetime(session, now)
    else:
        logger.info("%s call %s refused: %s", direction, call_id, admission.reason)
    return admission


async def _admit(
    session: AsyncSession, workspace_id: str, *, call_id: str, direction: CallDirection, seconds: int, now: datetime
) -> Admission:
    web = direction == CallDirection.WEB
    if await brakes.stopped(session, now):
        return Admission(0, "DIALING_PAUSED")
    workspace = await active_workspace(session, workspace_id)
    if workspace is None:
        return Admission(0, "WORKSPACE_SUSPENDED")
    approved = workspace.trust_level == TrustLevel.APPROVED
    pool = UsagePool.APPROVED if approved else UsagePool.SANDBOX
    if web and not approved:
        # Every start counts, connected or not: each one opens a room.
        if not await ratelimit.hit(
            session, f"webcall:{workspace_id}", limit=web_calls_per_day(),
            window_s=ratelimit.DAY_S, now=now,
        ):
            return Admission(0, "USER_CAP_CALLS")
    if not await line_free(session, workspace_id=workspace_id, call_id=call_id):
        return Admission(0, "CONCURRENCY")
    left = await pools.remaining(session, workspace_id=workspace_id, pool=pool, at=now, leave_out=call_id)
    shortest = min(seconds, MIN_CALL_S)
    if pools.affordable_seconds(left.pool_usd) < shortest or (not web and left.global_calls < 1):
        return Admission(0, "GLOBAL_POOL_EXHAUSTED")
    if not web and left.calls < 1:
        return Admission(0, "USER_CAP_CALLS")
    if not web and left.seconds < shortest:
        return Admission(0, "USER_CAP_MINUTES")
    if pools.affordable_seconds(left.usd) < shortest:
        return Admission(0, "USER_CAP_USD")
    granted = min(seconds, pools.affordable_seconds(min(left.usd, left.pool_usd)))
    granted = int(granted if web else min(granted, left.seconds))
    await pools.reserve_call(
        session, workspace_id=workspace_id, pool=pool, at=now, source_id=call_id, seconds=granted,
        source_kind=UsageSourceKind.WEB_CALL if web else UsageSourceKind.CALL,
    )
    return Admission(granted)


async def may_connect(session: AsyncSession, *, workspace_id: str, call_id: str) -> bool:
    """A browser call was admitted earlier; may it take a line now? Takes the global
    lock, so call it before locking the row."""
    await lock_lines(session)
    return not await brakes.dialing_paused(session) and await line_free(
        session, workspace_id=workspace_id, call_id=call_id
    )


async def granted_seconds(session: AsyncSession, call_id: str) -> int:
    """How long an admitted browser call may last; 0 if it never was."""
    call = await get_scoped(session, Call, call_id)
    if call is None:
        return 0
    booked = (
        await session.execute(
            select(UsageLedger.amount).where(
                UsageLedger.workspace_id == call.workspace_id,
                UsageLedger.source_kind == UsageSourceKind.WEB_CALL,
                UsageLedger.source_id == call_id,
                UsageLedger.category == UsageCategory.SECONDS,
            )
        )
    ).scalar_one_or_none()
    return int(booked or 0)


__all__ = [
    "LIVE_ATTEMPTS",
    "MIN_CALL_S",
    "Admission",
    "Lines",
    "active_workspace",
    "admit",
    "calls_per_day",
    "granted_seconds",
    "is_live",
    "line_free",
    "lines_full",
    "lines_in_use",
    "may_connect",
    "web_calls_per_day",
]
