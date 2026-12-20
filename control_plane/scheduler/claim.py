"""Which briefs are due, and in which order (ARCHITECTURE §5.2).

Nothing is decided here. :func:`due_briefs` proposes; the dialer then takes the
advisory locks, locks the one brief and looks again. So several schedulers, and
``fire_now`` in the control plane, may work on the same list.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from sqlalchemy import and_, func, or_, select

from control_plane.db.models import BriefAttempt, Call, CallBrief
from control_plane.db.session import session_scope
from control_plane.metering.lines import is_live
from control_plane.tenancy.scope import system_scope
from core.briefs.contract import BriefStatus

#: Briefs of one workspace in one pass, so that a campaign of thousands leaves
#: room for everybody else's calls.
PER_WORKSPACE = 3
BATCH = 20
#: Calls that began within this time count when workspaces take turns.
RECENT = timedelta(minutes=10)


@dataclass(frozen=True)
class DueBrief:
    id: str
    workspace_id: str
    personal: bool


async def due_briefs(*, now: datetime, personal_only: bool = False) -> list[DueBrief]:
    """The next briefs to try. People's own calls first; then workspaces take turns.

    Whose turn it is: the one with the fewest calls that are live or began just
    now. So 60 calls of one workspace do not go before the only one of another,
    however long they have waited. ``priority`` orders the calls within a turn.
    """
    own = (CallBrief.requested_purpose == "personal_self").is_(True)
    to_self = (BriefAttempt.effective_purpose == "personal_self").is_(True)
    used = (
        select(Call.workspace_id, to_self.label("own"), func.count().label("calls"))
        .select_from(Call)
        .outerjoin(BriefAttempt, BriefAttempt.id == Call.attempt_id)
        .where(or_(is_live(), Call.started_at > now - RECENT))
        .group_by(Call.workspace_id, to_self)
        .subquery("used")
    )
    due = (
        select(
            CallBrief.id,
            func.row_number()
            .over(
                partition_by=(CallBrief.workspace_id, own),
                order_by=(CallBrief.priority, CallBrief.next_attempt_at, CallBrief.id),
            )
            .label("place"),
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
    turn = due.c.place + func.coalesce(used.c.calls, 0)
    with system_scope("scheduler.due"):
        async with session_scope() as session:
            rows = await session.execute(
                select(CallBrief.id, CallBrief.workspace_id, own)
                .join(due, due.c.id == CallBrief.id)
                .outerjoin(used, and_(used.c.workspace_id == CallBrief.workspace_id, used.c.own == own))
                .where(due.c.place <= PER_WORKSPACE)
                .order_by(own.desc(), turn, CallBrief.priority, CallBrief.next_attempt_at, CallBrief.id)
                .limit(BATCH)
            )
            return [DueBrief(*row) for row in rows.all()]


__all__ = ["BATCH", "PER_WORKSPACE", "RECENT", "DueBrief", "due_briefs"]
