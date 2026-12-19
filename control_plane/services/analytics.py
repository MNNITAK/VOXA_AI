"""Analytics aggregations.

All queries are pushed into SQL rather than loading call rows and reducing in
Python - the analytics page is the one surface that touches every historical
call, and it should stay fast as the table grows.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import Float, case, cast, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Agent, Call
from core.config.enums import CallOutcome, CallStatus

#: Statuses that represent a call that actually connected and ran.
_CONNECTED = (CallStatus.COMPLETED, CallStatus.TRANSFERRED)

#: Enough to see which stage is slow. Each call brings all its turns into memory.
_LATENCY_CALLS = 2_000

#: Outcomes that count as a success for the success-rate headline.
_SUCCESS_OUTCOMES = (CallOutcome.GOAL_ACHIEVED, CallOutcome.TRANSFERRED_TO_HUMAN)


def _window(days: int) -> datetime:
    return datetime.now(timezone.utc) - timedelta(days=days)


async def overview(session: AsyncSession, *, days: int = 7) -> dict[str, Any]:
    """Headline metrics for the dashboard home and analytics pages."""
    since = _window(days)
    today = datetime.now(timezone.utc).replace(hour=0, minute=0, second=0, microsecond=0)

    totals = (
        await session.execute(
            select(
                func.count(Call.id),
                func.coalesce(func.sum(Call.duration_s), 0.0),
                func.coalesce(func.sum(Call.cost_total), 0.0),
                func.coalesce(func.avg(Call.duration_s), 0.0),
                func.coalesce(func.avg(Call.avg_latency_ms), 0.0),
                func.coalesce(func.sum(Call.turns), 0),
                func.coalesce(func.sum(Call.interruptions), 0),
            ).where(Call.created_at >= since)
        )
    ).one()

    calls_today = (
        await session.execute(
            select(func.count(Call.id)).where(Call.created_at >= today)
        )
    ).scalar_one()

    connected = (
        await session.execute(
            select(func.count(Call.id)).where(
                Call.created_at >= since, Call.status.in_(_CONNECTED)
            )
        )
    ).scalar_one()

    successful = (
        await session.execute(
            select(func.count(Call.id)).where(
                Call.created_at >= since, Call.outcome.in_(_SUCCESS_OUTCOMES)
            )
        )
    ).scalar_one()

    active_agents = (
        await session.execute(select(func.count(Agent.id)).where(Agent.is_active))
    ).scalar_one()

    total_calls = int(totals[0])
    total_seconds = float(totals[1])
    total_cost = float(totals[2])

    return {
        "window_days": days,
        "calls_total": total_calls,
        "calls_today": int(calls_today),
        "calls_connected": int(connected),
        "connect_rate": round(connected / total_calls, 4) if total_calls else 0.0,
        "success_rate": round(successful / total_calls, 4) if total_calls else 0.0,
        "avg_duration_s": round(float(totals[3]), 1),
        "avg_latency_ms": round(float(totals[4]), 1),
        "total_minutes": round(total_seconds / 60, 1),
        "total_cost": round(total_cost, 4),
        "cost_per_call": round(total_cost / total_calls, 5) if total_calls else 0.0,
        "cost_per_minute": round(total_cost / (total_seconds / 60), 5) if total_seconds else 0.0,
        "total_turns": int(totals[5]),
        "interruptions": int(totals[6]),
        "active_agents": int(active_agents),
    }


async def timeseries(session: AsyncSession, *, days: int = 14) -> list[dict[str, Any]]:
    """Daily call volume, cost and latency for the trend charts."""
    since = _window(days)
    day = func.date(Call.created_at)

    rows = await session.execute(
        select(
            day.label("day"),
            func.count(Call.id),
            func.coalesce(func.sum(Call.cost_total), 0.0),
            func.coalesce(func.avg(Call.duration_s), 0.0),
            func.coalesce(func.avg(Call.avg_latency_ms), 0.0),
            func.sum(case((Call.status.in_(_CONNECTED), 1), else_=0)),
        )
        .where(Call.created_at >= since)
        .group_by(day)
        .order_by(day)
    )

    return [
        {
            "date": str(r[0]),
            "calls": int(r[1]),
            "cost": round(float(r[2]), 4),
            "avg_duration_s": round(float(r[3]), 1),
            "avg_latency_ms": round(float(r[4]), 1),
            "connected": int(r[5] or 0),
        }
        for r in rows
    ]


async def by_outcome(session: AsyncSession, *, days: int = 30) -> list[dict[str, Any]]:
    rows = await session.execute(
        select(Call.outcome, func.count(Call.id))
        .where(Call.created_at >= _window(days))
        .group_by(Call.outcome)
        .order_by(func.count(Call.id).desc())
    )
    return [{"outcome": r[0] or "unknown", "count": int(r[1])} for r in rows]


async def by_sentiment(session: AsyncSession, *, days: int = 30) -> list[dict[str, Any]]:
    rows = await session.execute(
        select(Call.sentiment, func.count(Call.id))
        .where(Call.created_at >= _window(days))
        .group_by(Call.sentiment)
    )
    return [{"sentiment": r[0] or "neutral", "count": int(r[1])} for r in rows]


async def by_language(session: AsyncSession, *, days: int = 30) -> list[dict[str, Any]]:
    rows = await session.execute(
        select(Call.language, func.count(Call.id), func.coalesce(func.avg(Call.duration_s), 0.0))
        .where(Call.created_at >= _window(days), Call.language.isnot(None))
        .group_by(Call.language)
        .order_by(func.count(Call.id).desc())
    )
    return [
        {"language": r[0], "count": int(r[1]), "avg_duration_s": round(float(r[2]), 1)}
        for r in rows
    ]


async def by_agent(session: AsyncSession, *, days: int = 30) -> list[dict[str, Any]]:
    rows = await session.execute(
        select(
            Agent.id,
            Agent.name,
            func.count(Call.id),
            func.coalesce(func.sum(Call.cost_total), 0.0),
            func.coalesce(func.avg(Call.duration_s), 0.0),
            func.coalesce(func.avg(Call.avg_latency_ms), 0.0),
            func.sum(case((Call.outcome.in_(_SUCCESS_OUTCOMES), 1), else_=0)),
        )
        .join(Call, Call.agent_id == Agent.id)
        .where(Call.created_at >= _window(days))
        .group_by(Agent.id, Agent.name)
        .order_by(func.count(Call.id).desc())
    )

    out = []
    for r in rows:
        total = int(r[2])
        out.append(
            {
                "agent_id": r[0],
                "agent_name": r[1],
                "calls": total,
                "cost": round(float(r[3]), 4),
                "avg_duration_s": round(float(r[4]), 1),
                "avg_latency_ms": round(float(r[5]), 1),
                "success_rate": round(int(r[6] or 0) / total, 4) if total else 0.0,
            }
        )
    return out


async def provider_usage(session: AsyncSession, *, days: int = 30) -> dict[str, Any]:
    """How often each provider actually served traffic.

    ``providers_used`` is JSON, and JSON aggregation differs across engines, so
    this one reduces in Python - over a bounded window that is cheap, and it
    keeps the query portable between SQLite and Postgres.
    """
    rows = await session.execute(
        select(Call.providers_used, Call.cost_breakdown).where(
            Call.created_at >= _window(days), Call.providers_used.isnot(None)
        )
    )

    counts: dict[str, dict[str, int]] = {"stt": {}, "tts": {}, "llm": {}}
    spend = {"stt": 0.0, "tts": 0.0, "llm": 0.0, "telephony": 0.0}

    for used, cost in rows:
        for modality in counts:
            if provider := (used or {}).get(modality):
                counts[modality][provider] = counts[modality].get(provider, 0) + 1
        for key in spend:
            spend[key] += float((cost or {}).get(key, 0.0))

    return {
        "usage": {
            modality: sorted(
                ({"provider": p, "calls": c} for p, c in providers.items()),
                key=lambda e: e["calls"],
                reverse=True,
            )
            for modality, providers in counts.items()
        },
        "spend": {k: round(v, 4) for k, v in spend.items()},
    }


async def latency_breakdown(session: AsyncSession, *, days: int = 7) -> dict[str, Any]:
    """Average latency decomposed by stage, across the latest calls of the period.

    This is what tells an operator *which* provider to change when the agent
    starts feeling slow.
    """
    rows = await session.execute(
        select(Call.metrics).where(
            Call.created_at >= _window(days),
            Call.metrics.isnot(None),
            Call.turns > 0,
        ).order_by(Call.created_at.desc()).limit(_LATENCY_CALLS)
    )

    stages = {"endpoint_ms": [], "llm_ttft_ms": [], "tts_ttfb_ms": [], "response_ms": []}
    for (metrics,) in rows:
        for turn in (metrics or {}).get("turn_detail", []):
            for stage, values in stages.items():
                if (value := turn.get(stage)) and value > 0:
                    values.append(float(value))

    def stat(values: list[float], pct: float) -> float:
        if not values:
            return 0.0
        ordered = sorted(values)
        return round(ordered[min(len(ordered) - 1, int(len(ordered) * pct))], 1)

    return {
        "samples": len(stages["response_ms"]),
        "stages": {
            stage: {
                "avg": round(sum(values) / len(values), 1) if values else 0.0,
                "p50": stat(values, 0.50),
                "p95": stat(values, 0.95),
            }
            for stage, values in stages.items()
        },
    }


async def recent_failures(session: AsyncSession, *, limit: int = 20) -> list[dict[str, Any]]:
    """Most recent failed calls, for the Logs page."""
    rows = await session.execute(
        select(Call)
        .where(Call.status == CallStatus.FAILED)
        .order_by(Call.created_at.desc())
        .limit(limit)
    )
    return [
        {
            "call_id": c.id,
            "phone_number": c.phone_number,
            "agent_id": c.agent_id,
            "error": c.error,
            "created_at": c.created_at.isoformat() if c.created_at else None,
            "attempt": c.attempt,
        }
        for c in rows.scalars().all()
    ]
