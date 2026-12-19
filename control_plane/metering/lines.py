"""How many calls may run at once, and who gets the last lines (ARCHITECTURE §5.2, §6.7).

``MAX_CONCURRENT_CALLS`` counts every live call: dialled, inbound and browser.
``PERSONAL_RESERVE_PCT`` of them is kept for people's own wake-ups and reminders.
That holds only if **everything else asks first**: the dialer counts under the
dial lock, and whoever lets in a call that is not dialled calls :func:`take_line`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from sqlalchemy import and_, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.locks import lock_lines
from control_plane.db.models import BriefAttempt, Call
from control_plane.tenancy.scope import system_scope
from core.config.enums import CallStatus, FinalSource
from core.config.settings import get_settings


def is_live():
    """SQL: this call uses a line."""
    return and_(
        Call.final_source == FinalSource.NONE,
        or_(
            Call.status.in_((CallStatus.DIALING, CallStatus.RINGING, CallStatus.IN_PROGRESS)),
            # Hung up by us, but not over yet.
            and_(Call.status == CallStatus.CANCELED, Call.started_at.is_not(None)),
        ),
    )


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
    with system_scope("metering.lines"):
        personal, total = (
            await session.execute(
                select(
                    func.count().filter(BriefAttempt.effective_purpose == "personal_self"),
                    func.count(),
                )
                .select_from(Call)
                .outerjoin(BriefAttempt, BriefAttempt.id == Call.attempt_id)
                .where(is_live())
            )
        ).one()
    settings = get_settings()
    limit = settings.max_concurrent_calls
    reserve = math.ceil(limit * min(max(settings.personal_reserve_pct, 0), 100) / 100)
    free = limit - total
    return Lines(personal=free, others=min(free, limit - reserve - (total - personal)))


async def take_line(session: AsyncSession, *, personal: bool = False) -> bool:
    """Whether one more browser or inbound call may start.

    True: make the call ``in_progress`` in this transaction and commit soon; no
    dial is decided until then. Call it before locking any row. ``personal`` is
    for callers who have proved to be the user.
    """
    await lock_lines(session)
    return (await free_lines(session)).free(personal=personal)


__all__ = ["Lines", "free_lines", "is_live", "take_line"]
