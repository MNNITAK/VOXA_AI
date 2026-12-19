"""Quality checks: starting, cancelling, reading, and the ``sim.batch`` job (§11.2 B2).

A finished simulated call is a row of its own, and the job goes on after the last
one. So a restart loses the call in progress and nothing else.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.builder.callers import PERSONAS
from control_plane.builder.checks import summarise
from control_plane.builder.schemas import (
    OwnerLanguage,
    QualityCheckCreate,
    QualityCheckDetail,
    QualityCheckOut,
    SimulatedCallOut,
)
from control_plane.builder.usage import pool
from control_plane.db.models import Agent, SimResult, SimRun
from control_plane.db.session import session_scope
from control_plane.events.outbox import emit
from control_plane.events.types import EventType
from control_plane.jobs import ClaimedJob, enqueue
from control_plane.security import ratelimit
from control_plane.tenancy.queries import get_scoped, require_scoped, tenant_key
from control_plane.tenancy.scope import require_tenant_scope
from core.config.enums import SimRunStatus
from core.config.schemas import AgentConfig
from core.config.settings import get_settings
from core.utils.clock import system_clock

logger = logging.getLogger(__name__)

#: A slow job. Payload ``{"run_id"}``.
SIM_BATCH_JOB = "sim.batch"
#: Every deploy in the middle of a check uses one up.
MAX_ATTEMPTS = 20
GIVE_UP_AT = 3
LIMIT_KEY = "builder.check"
ACTIVE = (SimRunStatus.QUEUED, SimRunStatus.RUNNING)
#: A running check writes after every answer of the model. One silent for this long is dead.
DEAD_AFTER = timedelta(hours=1)
#: Calls in a row that could not be held before giving up.
MAX_ERRORS = 2

MESSAGES: dict[str, dict[OwnerLanguage, str]] = {
    "run_budget": {
        "en": "This check reached its spending limit after {done} of {total} calls.",
        "hi": "{total} में से {done} कॉल के बाद इस जाँच की ख़र्च सीमा पूरी हो गई।",
    },
    "daily_budget": {
        "en": "Today's budget for AI ran out after {done} of {total} calls. Try again tomorrow.",
        "hi": "{total} में से {done} कॉल के बाद आज का AI बजट ख़त्म हो गया। कल फिर कोशिश करें।",
    },
    "paused": {
        "en": "AI is switched off for now. The check stopped after {done} of {total} calls. Try again later.",
        "hi": "AI अभी बंद रखा गया है। {total} में से {done} कॉल के बाद जाँच रुक गई। थोड़ी देर बाद फिर कोशिश करें।",
    },
    "no_service": {
        "en": "The AI service did not answer. Try again later.",
        "hi": "AI सेवा से जवाब नहीं मिला। थोड़ी देर बाद फिर कोशिश करें।",
    },
    "broken": {
        "en": "Something went wrong on our side. Start the check again.",
        "hi": "हमारी तरफ़ से कुछ गड़बड़ हुई। जाँच फिर से शुरू करें।",
    },
}


class AlreadyRunning(Exception):
    """One check at a time per workspace."""


class CheckLimitReached(Exception):
    """The workspace used today's checks."""


class UnknownPersona(ValueError):
    pass


# --------------------------------------------------------------------------- #
#  For the API
# --------------------------------------------------------------------------- #


async def start(session: AsyncSession, asked: QualityCheckCreate) -> SimRun:
    settings, now = get_settings(), system_clock.now()
    if unknown := [p for p in asked.personas if p not in PERSONAS]:
        raise UnknownPersona(f"Unknown callers: {', '.join(unknown)}")
    agent = await require_scoped(session, Agent, asked.agent_id)
    # Counting locks the counter's row, so two starts at once queue up here. Any
    # exception below takes the count back.
    allowed = await ratelimit.hit(
        session, tenant_key(LIMIT_KEY), limit=settings.sim_daily_runs, window_s=ratelimit.DAY_S, now=now
    )
    await session.execute(
        update(SimRun)
        .where(SimRun.status == SimRunStatus.RUNNING, SimRun.updated_at < now - DEAD_AFTER)
        .values(status=SimRunStatus.FAILED, finished_at=now, error=MESSAGES["broken"][asked.owner_language])
    )
    active = select(func.count()).select_from(SimRun).where(SimRun.status.in_(ACTIVE))
    if (await session.execute(active)).scalar_one():
        raise AlreadyRunning
    if not allowed:
        raise CheckLimitReached
    run = SimRun(
        agent_id=agent.id,
        agent_version=agent.version,
        agent_config=agent.config,
        personas=list(dict.fromkeys(asked.personas)) or list(PERSONAS),
        total=min(asked.calls, settings.sim_max_calls),
        owner_language=asked.owner_language,
    )
    session.add(run)
    await session.flush()
    await enqueue(
        session, SIM_BATCH_JOB, {"run_id": run.id}, key=f"sim:{run.id}", run_at=now, max_attempts=MAX_ATTEMPTS
    )
    return run


async def recent(session: AsyncSession, agent_id: str | None) -> list[SimRun]:
    query = select(SimRun).order_by(SimRun.created_at.desc()).limit(50)
    if agent_id:
        query = query.where(SimRun.agent_id == agent_id)
    return list((await session.execute(query)).scalars())


async def detail(session: AsyncSession, run_id: str) -> QualityCheckDetail:
    run = await require_scoped(session, SimRun, run_id)
    rows = (
        await session.execute(select(SimResult).where(SimResult.run_id == run.id).order_by(SimResult.seq))
    ).scalars()
    results = [
        SimulatedCallOut(
            id=r.id, seq=r.seq, persona=r.persona, verdict=r.verdict, failures=r.failures,
            went_well=(r.metrics or {}).get("went_well") or [], transcript=r.transcript,
        )
        for r in rows
    ]
    good, bad = summarise([(r.went_well, r.failures) for r in results])
    return QualityCheckDetail(
        **QualityCheckOut.model_validate(run).model_dump(), results=results, went_well=good, to_fix=bad
    )


async def cancel(session: AsyncSession, run_id: str) -> SimRun:
    """The call in progress ends with the model's next answer. Twice is harmless."""
    run = await require_scoped(session, SimRun, run_id, for_update=True)
    if run.status in ACTIVE:
        run.status, run.finished_at = SimRunStatus.CANCELLED, system_clock.now()
        await session.flush()
    return run


# --------------------------------------------------------------------------- #
#  The job
# --------------------------------------------------------------------------- #


async def run_quality_check(job: ClaimedJob) -> None:
    run_id = job.payload["run_id"]
    try:
        await _run(run_id)
    except Exception:
        # The database may have been away for a moment; a third time is a fault of ours.
        if job.attempt < GIVE_UP_AT:
            raise
        logger.exception("quality check %s given up", run_id)
        await _finish(run_id, "broken")


async def _run(run_id: str) -> None:
    # The simulator registers its providers when it is imported; the API never does.
    from control_plane.builder.budget import RunBudget, Stopped
    from control_plane.builder.simulate import CallFailed, simulate

    now = system_clock.now()
    async with session_scope() as session:
        run = await get_scoped(session, SimRun, run_id, for_update=True)
        if run is None or run.status not in ACTIVE:
            return
        run.status, run.started_at, run.updated_at = SimRunStatus.RUNNING, run.started_at or now, now
        found = await session.execute(select(SimResult.seq).where(SimResult.run_id == run_id))
        done = set(found.scalars())
    config = AgentConfig.model_validate(run.agent_config)
    reader: Any = run.owner_language
    budget = RunBudget(run_id, pool=await pool())

    errors = 0
    for seq in range(run.total):
        if seq in done:
            continue
        persona = PERSONAS[run.personas[seq % len(run.personas)]]
        try:
            held = await simulate(config, persona, budget, reader)
        except Stopped as stop:
            if str(stop) != "cancelled":
                await _finish(run_id, str(stop))
            return
        except CallFailed as exc:
            logger.warning("quality check %s: call %d could not be held: %s", run_id, seq, exc)
            errors += 1
            if errors >= MAX_ERRORS:
                await _finish(run_id, "no_service")
                return
            await _store(run_id, seq, persona.id, verdict="error", cost_usd=budget.call_usd)
            continue
        errors = 0
        await _store(
            run_id, seq, persona.id,
            verdict="failed" if held.verdict.failures else "passed",
            failures=held.verdict.failures,
            transcript=held.transcript,
            metrics={"went_well": held.verdict.went_well, "duration_s": round(held.duration_s, 1)},
            cost_usd=held.cost_usd,
        )
    await _finish(run_id, None)


async def _store(run_id: str, seq: int, persona: str, **values: Any) -> None:
    """Once per call, whoever else ran it. The totals are counted, never added to."""
    async with session_scope() as session:
        await session.execute(
            insert(SimResult)
            .values(
                workspace_id=require_tenant_scope().workspace_id, run_id=run_id, seq=seq, persona=persona, **values
            )
            .on_conflict_do_nothing(constraint="uq_sim_result_seq")
        )
        counts = dict(
            tuple(row)
            for row in await session.execute(
                select(SimResult.verdict, func.count()).where(SimResult.run_id == run_id).group_by(SimResult.verdict)
            )
        )
        await session.execute(
            update(SimRun)
            .where(SimRun.id == run_id)
            .values(
                passed=counts.get("passed", 0), failed=counts.get("failed", 0), updated_at=system_clock.now()
            )
        )


async def _finish(run_id: str, problem: str | None) -> None:
    """End a check that is still running, and tell the owner, both once."""
    now = system_clock.now()
    async with session_scope() as session:
        run = await get_scoped(session, SimRun, run_id, for_update=True)
        if run is None or run.status not in ACTIVE:
            return
        judged = run.passed + run.failed
        if problem:
            reader: Any = run.owner_language
            run.error = MESSAGES[problem][reader].format(done=judged, total=run.total)
        # Half a check that ran out of money is still worth reading.
        useful = judged and problem in (None, "run_budget", "daily_budget", "paused")
        run.status = SimRunStatus.DONE if useful else SimRunStatus.FAILED
        if not useful and not problem:
            run.error = MESSAGES["no_service"][run.owner_language]
        run.finished_at = now
        if useful:
            await emit(
                session,
                EventType.QUALITY_CHECK_COMPLETED,
                subject_type="quality_check",
                subject_id=run.id,
                payload={
                    "check_id": run.id, "agent_id": run.agent_id, "passed": run.passed, "failed": run.failed,
                    "total": judged,
                },
                occurred_at=now,
            )
