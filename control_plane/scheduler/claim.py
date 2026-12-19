"""Which briefs are due, and whether there is a line free (ARCHITECTURE §5.2).

Nothing is decided here. :func:`due_briefs` proposes; the dialer then takes the
advisory locks, locks the one brief and looks again. So several schedulers, and
``fire_now`` in the control plane, may work on the same list.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import BriefAttempt, Call, CallBrief
from control_plane.db.session import session_scope
from control_plane.tenancy.scope import system_scope
from core.briefs.contract import BriefStatus
from core.config.enums import CallStatus, FinalSource
from core.config.settings import get_settings

#: Briefs of one workspace in one pass, so that a campaign of thousands leaves
#: room for everybody else's calls.
PER_WORKSPACE = 3
BATCH = 20


@dataclass(frozen=True)
class DueBrief:
    id: str
    workspace_id: str
    personal: bool


@dataclass(frozen=True)
class Lines:
    """What may be dialled now. Part of ``MAX_CONCURRENT_CALLS`` is kept for
    people's own wake-ups and reminders: other calls never fill it."""

    personal: int
    others: int

    def free(self, *, personal: bool) -> bool:
        return (self.personal if personal else self.others) > 0


async def free_lines(session: AsyncSession) -> Lines:
    """Count live calls of every workspace. Exact under the global dial lock.

    Flush first: what is pending would be written outside its scope.
    """
    await session.flush()
    with system_scope("scheduler.lines"):
        personal, total = (
            await session.execute(
                select(
                    func.count().filter(BriefAttempt.effective_purpose == "personal_self"),
                    func.count(),
                )
                .select_from(Call)
                .outerjoin(BriefAttempt, BriefAttempt.id == Call.attempt_id)
                .where(
                    Call.final_source == FinalSource.NONE,
                    or_(
                        Call.status.in_((CallStatus.DIALING, CallStatus.RINGING, CallStatus.IN_PROGRESS)),
                        # Hung up by us, but not over yet.
                        and_(Call.status == CallStatus.CANCELED, Call.started_at.is_not(None)),
                    ),
                )
            )
        ).one()
    settings = get_settings()
    limit = settings.max_concurrent_calls
    reserve = math.ceil(limit * min(max(settings.personal_reserve_pct, 0), 100) / 100)
    free = limit - total
    return Lines(personal=free, others=min(free, limit - reserve - (total - personal)))


async def due_briefs(*, now: datetime, personal_only: bool = False) -> list[DueBrief]:
    """The next briefs to try, fairly across workspaces; people's own calls first."""
    own = (CallBrief.requested_purpose == "personal_self").is_(True)
    order = (own.desc(), CallBrief.priority, CallBrief.next_attempt_at, CallBrief.id)
    due = (
        select(
            CallBrief.id,
            func.row_number().over(partition_by=CallBrief.workspace_id, order_by=order).label("place"),
        )
        .where(
            CallBrief.status == BriefStatus.SCHEDULED,
            CallBrief.paused_at.is_(None),
            CallBrief.cancelled_at.is_(None),
            CallBrief.is_series.is_(False),
            CallBrief.next_attempt_at <= now,
            *([own] if personal_only else []),
        )
        .subquery("due")
    )
    with system_scope("scheduler.due"):
        async with session_scope() as session:
            rows = await session.execute(
                select(CallBrief.id, CallBrief.workspace_id, own)
                .join(due, due.c.id == CallBrief.id)
                .where(due.c.place <= PER_WORKSPACE)
                .order_by(*order)
                .limit(BATCH)
            )
            return [DueBrief(*row) for row in rows.all()]


__all__ = ["BATCH", "PER_WORKSPACE", "DueBrief", "Lines", "due_briefs", "free_lines"]
