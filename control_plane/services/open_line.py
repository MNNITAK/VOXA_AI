"""One agent of a platform admin that anybody may call on the shared number, for a while (ARCHITECTURE §10).

For showing an agent to people who have no account. It is one ``system_flags`` row:
it ends by itself, and every limit is read from the calls and the ledger, so nothing
has to be reset or switched off.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.compliance.gate import closed_to_everybody
from control_plane.db.models import Call, Contact, DncEntry, UsageLedger, User, UserPhone, Workspace
from control_plane.metering import brakes, pools
from control_plane.metering.ledger import ledger_day
from control_plane.security import ratelimit
from core.config.enums import CallDirection, ContactStage, TrustLevel, UsageCategory, UsageSourceKind

logger = logging.getLogger(__name__)

FLAG = "open_line"
#: ``call_metadata["route"]`` of its calls.
ROUTE = "open"
#: No single call is longer.
CALL_S = 300


class Limits(BaseModel):
    """Per day, counted from midnight in India."""

    model_config = ConfigDict(extra="forbid")

    calls_per_caller: int = Field(default=3, ge=1, le=20)
    calls_per_day: int = Field(default=30, ge=1, le=200)
    minutes_per_day: int = Field(default=60, ge=1, le=600)
    usd_per_day: float = Field(default=2.0, ge=0.05, le=20, allow_inf_nan=False)


class OpenLine(Limits):
    workspace_id: str
    agent_id: str
    until: AwareDatetime


class Usage(BaseModel):
    """Today, with the calls in progress at their full length."""

    calls: int
    minutes: float
    usd: float


async def current(session: AsyncSession, now: datetime) -> OpenLine | None:
    """The line, while it is open. Needs a system scope: its workspace is not the caller's."""
    stored = await pools.flag(session, FLAG)
    if not stored:
        return None
    try:
        line = OpenLine.model_validate(stored)
    except ValidationError:
        logger.error("the open line is closed: its settings cannot be read")
        return None
    if now >= line.until:
        return None
    # It lasts no longer than what made it possible.
    allowed = select(Workspace.id).join(User, User.id == Workspace.owner_user_id).where(
        Workspace.id == line.workspace_id, Workspace.trust_level == TrustLevel.APPROVED, User.is_platform_admin,
    )
    return line if (await session.execute(allowed)).first() else None


async def open_for(session: AsyncSession, line: OpenLine, caller: str | None) -> bool:
    """Not for our users, nor for people who asked not to be called: both keep the
    route they have, where they find their assistant or can take that back."""
    if caller is None:
        return True
    ours = select(UserPhone.id).where(UserPhone.e164 == caller, UserPhone.verified_at.is_not(None))
    listed = select(DncEntry.id).where(DncEntry.phone == caller, DncEntry.workspace_id == line.workspace_id)
    stopped = select(Contact.id).where(
        Contact.phone_number == caller, Contact.workspace_id == line.workspace_id,
        or_(Contact.do_not_call.is_(True), Contact.stage == ContactStage.DO_NOT_CALL),
    )
    for found in (ours, listed, stopped):
        if (await session.execute(found.limit(1))).first():
            return False
    return not await closed_to_everybody(session, caller)


async def usage(session: AsyncSession, now: datetime) -> Usage:
    """Needs the scope of the line's workspace."""
    rows = await session.execute(
        select(UsageLedger.category, func.coalesce(func.sum(UsageLedger.amount), 0))
        .join(Call, (Call.id == UsageLedger.source_id) & (Call.workspace_id == UsageLedger.workspace_id))
        .where(
            UsageLedger.day == ledger_day(now), UsageLedger.source_kind == UsageSourceKind.CALL,
            Call.direction == CallDirection.INBOUND, Call.call_metadata["route"].as_string() == ROUTE,
        )
        .group_by(UsageLedger.category)
    )
    used: dict[str, Any] = {category: float(amount) for category, amount in rows}
    return Usage(
        calls=round(used.get(UsageCategory.CALLS, 0)), minutes=used.get(UsageCategory.SECONDS, 0) / 60,
        usd=used.get(UsageCategory.USD, 0),
    )


async def allowance(session: AsyncSession, line: OpenLine, caller: str | None, now: datetime) -> tuple[float, str]:
    """How many seconds the next call may last, or 0 and why. Only final under ``lock_lines``."""
    # Everybody who withholds their number is one caller.
    same = Call.phone_number == caller if caller else Call.phone_number.not_like("+%")
    earlier = select(func.count()).select_from(Call).where(
        same, Call.direction == CallDirection.INBOUND, Call.call_metadata["route"].as_string() == ROUTE,
        Call.started_at >= ratelimit.window_start(now, ratelimit.DAY_S),
    )
    if (await session.execute(earlier)).scalar_one() >= line.calls_per_caller:
        return 0, "CALLER_CAP_CALLS"
    used = await usage(session, now)
    if used.calls >= line.calls_per_day:
        return 0, "USER_CAP_CALLS"
    minutes = (line.minutes_per_day - used.minutes) * 60
    money = pools.affordable_seconds(line.usd_per_day - used.usd)
    return min(minutes, money, CALL_S), "USER_CAP_MINUTES" if minutes < money else "USER_CAP_USD"


async def start(session: AsyncSession, line: OpenLine, *, now: datetime) -> None:
    await brakes.set_flag(session, FLAG, line.model_dump(mode="json"), at=now)


async def stop(session: AsyncSession, *, now: datetime) -> None:
    await brakes.set_flag(session, FLAG, {}, at=now)


__all__ = ["CALL_S", "ROUTE", "Limits", "OpenLine", "Usage", "allowance", "current", "open_for", "start", "stop", "usage"]
