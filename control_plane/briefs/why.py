"""Why a call did not happen, or will not: in codes the dashboard has words for (ARCHITECTURE §6.7)."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Iterable
from datetime import datetime, time, timedelta
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs import settle
from control_plane.briefs.lists import in_a_list
from control_plane.compliance.gate import DAILY_LIMITS, DialRequest, ReasonCode, preview_dial
from control_plane.db.models import Call, CallBrief, ComplianceAudit
from control_plane.metering import pools
from control_plane.metering.ledger import LEDGER_TZ, ledger_day
from control_plane.tenancy.queries import get_scoped
from core.briefs.contract import BriefConstraints, BriefStatus
from core.config.enums import CallDirection, UsageCategory, UsagePool

logger = logging.getLogger(__name__)

#: Asking these again leads to the same answer.
FINAL_REFUSALS = frozenset({"ON_DNC", "DND_REGISTERED", "INVALID_NUMBER", "COUNTRY_NOT_ALLOWED"})
#: Pass by themselves within minutes, so they say nothing about a later call.
_PASSING = frozenset({ReasonCode.CONCURRENCY, ReasonCode.FREQ_CAP_IN_FLIGHT, ReasonCode.DIALING_PAUSED})

Meter = Literal["calls", "minutes", "usd"]
_METERS: dict[str, tuple[Meter, UsageCategory]] = {
    ReasonCode.USER_CAP_CALLS: ("calls", UsageCategory.CALLS),
    ReasonCode.USER_CAP_MINUTES: ("minutes", UsageCategory.SECONDS),
    ReasonCode.USER_CAP_USD: ("usd", UsageCategory.USD),
}


class LimitReached(BaseModel):
    meter: Meter
    used: float
    limit: float
    resets_at: datetime


class Why(BaseModel):
    """Why somebody has not been called (yet)."""

    #: ``put_off``: will be tried at ``retry_at``. ``refused`` and ``failed`` are over.
    kind: Literal["put_off", "waiting", "refused", "failed"]
    codes: list[str]
    retry_at: datetime | None = None
    #: The daily limits among ``codes``, while their day lasts.
    limits: list[LimitReached] = []


def so_far(brief: CallBrief, audit: ComplianceAudit | None, now: datetime) -> Why | None:
    """From what happened. ``audit``: the gate's last decision about the brief."""
    if brief.status == BriefStatus.FAILED:
        codes = [brief.failure_reason or "FAILED"]
        refused = audit is not None and audit.verdict != "allow" and brief.failure_reason in audit.reason_codes
        if refused:
            codes = list(dict.fromkeys([*codes, *audit.reason_codes]))
        return Why(kind="refused" if refused or codes[0] in FINAL_REFUSALS else "failed", codes=codes)
    if brief.status != BriefStatus.SCHEDULED:
        return None
    if brief.deferred_since is not None:
        # Without a decision of the gate it was the list's own calling hours.
        known = audit is not None and audit.verdict == "defer" and audit.occurred_at >= brief.deferred_since
        return Why(
            kind="put_off", codes=list(audit.reason_codes) if known else ["OUTSIDE_WINDOW"],
            retry_at=brief.next_attempt_at,
        )
    if brief.attempts_made:
        return Why(kind="put_off", codes=["NOT_REACHED"], retry_at=brief.next_attempt_at)
    if brief.next_attempt_at is not None and brief.next_attempt_at <= now:
        return Why(kind="waiting", codes=["NO_FREE_LINE"], retry_at=None)
    return None


async def with_limits(
    session: AsyncSession, whys: Iterable[tuple[Why, str, UsagePool, datetime]], *, now: datetime
) -> None:
    """Fill in ``limits`` of each ``(why, workspace, pool, when it was decided)``."""
    known: dict[tuple[str, UsagePool, object, str], LimitReached | None] = {}
    for why, workspace_id, pool, at in whys:
        if (day := ledger_day(at)) < ledger_day(now):
            continue
        for code in why.codes:
            if code not in _METERS:
                continue
            key = (workspace_id, pool, day, code)
            if key not in known:
                known[key] = await _limit(session, code, workspace_id, pool, at)
            if found := known[key]:
                why.limits.append(found)


async def _limit(
    session: AsyncSession, code: str, workspace_id: str, pool: UsagePool, at: datetime
) -> LimitReached | None:
    meter, category = _METERS[code]
    cap = getattr(await pools.workspace_caps(session, workspace_id, pool), meter)
    if cap is None:
        return None
    used = await pools.total(
        session, category=category, at=at, workspace_id=workspace_id, pool=pool,
        kinds=None if meter == "usd" else pools.PHONE_KINDS,
    )
    return LimitReached(
        meter=meter, used=round(used / 60 if meter == "minutes" else used, 4), limit=cap,
        resets_at=datetime.combine(ledger_day(at) + timedelta(days=1), time(), LEDGER_TZ),
    )


def pool_of(own_phone: bool) -> UsagePool:
    return UsagePool.SELF if own_phone else UsagePool.APPROVED


async def explain(session: AsyncSession, brief: CallBrief, *, now: datetime) -> Why | None:
    """What stopped the brief, or would stop it as things are. None: nothing does."""
    if brief.is_series or brief.paused_at is not None:
        return None
    if brief.status == BriefStatus.SCHEDULED and brief.deferred_since is None and not brief.attempts_made:
        return await _ahead(session, brief, now=now)
    audit = (
        await session.execute(
            select(ComplianceAudit).where(ComplianceAudit.brief_id == brief.id)
            .order_by(ComplianceAudit.occurred_at.desc(), ComplianceAudit.id.desc()).limit(1)
        )
    ).scalar_one_or_none()
    why = so_far(brief, audit, now)
    if why and audit:
        await with_limits(session, [(why, brief.workspace_id, pool_of(audit.exempt), audit.occurred_at)], now=now)
    return why


async def explain_call(session: AsyncSession, call: Call, *, now: datetime) -> Why | None:
    """For a call that was never dialled."""
    if call.direction != CallDirection.OUTBOUND or call.started_at is not None or not call.brief_id:
        return None
    brief = await get_scoped(session, CallBrief, call.brief_id)
    return await explain(session, brief, now=now) if brief else None


async def _ahead(session: AsyncSession, brief: CallBrief, *, now: datetime) -> Why | None:
    """The gate's answer for the moment the call is planned for."""
    at = max(now, brief.next_attempt_at or now)
    constraints = BriefConstraints.model_validate((brief.spec or {}).get("constraints") or {})
    window = settle.schedule_of(brief).window
    try:
        decision = await preview_dial(
            session,
            DialRequest(
                call_id=str(uuid.uuid4()), attempt_id=None, phone=brief.target_phone, caller_id_number_id=None,
                requested_purpose=brief.requested_purpose, self_demo=brief.self_demo, workspace_id=brief.workspace_id,
                user_id=brief.user_id, agent_id=brief.agent_id, brief_id=brief.id, contact_id=brief.contact_id,
                actor="system:explain", is_admin_actor=brief.created_by == "admin",
                recipient_tz=brief.target_timezone, disclose_ai=constraints.disclose_ai, window=None, now=at,
                kind=brief.kind, preset=brief.preset, max_duration_s=constraints.max_duration_s,
            ),
        )
    except ValueError as exc:
        logger.warning("brief %s: cannot tell whether it may be called: %s", brief.id, exc)
        return None
    if decision.verdict == "allow" and (opens := settle.in_hours(brief, at)) > at:
        return Why(kind="put_off", codes=["OUTSIDE_WINDOW"], retry_at=opens)
    codes = [code for code in decision.reasons if at == now or code not in _PASSING]
    if decision.verdict == "allow" or not codes:
        return None
    over = decision.verdict == "block" or (
        window is None and not in_a_list(brief) and DAILY_LIMITS & set(codes)
    )
    retry_at = None
    if not over and decision.retry_at is not None:
        move = settle.next_day if DAILY_LIMITS & set(codes) else settle.in_hours
        retry_at = move(brief, decision.retry_at)
    why = Why(kind="refused" if over else "put_off", codes=[str(code) for code in codes], retry_at=retry_at)
    await with_limits(session, [(why, brief.workspace_id, pool_of(decision.exempt), at)], now=now)
    return why


__all__ = ["FINAL_REFUSALS", "LimitReached", "Why", "explain", "explain_call", "pool_of", "so_far", "with_limits"]
