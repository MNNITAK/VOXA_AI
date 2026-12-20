"""The ``call.analyze`` job: summary, outcome and captured fields (ARCHITECTURE §4.5).

One metered LLM call per revision of a call's record. A call upgraded by a late
report gets a new revision, and a result for an older one is dropped.

If the call belongs to a brief, the same reading also looks for what the brief
asked for, and the brief gets its result (``briefs.evaluate``).
"""

from __future__ import annotations

import logging
from typing import Any

from control_plane.briefs import lifecycle
from control_plane.briefs.evaluate import analysis_config, load_spec
from control_plane.db.models import Agent, BriefAttempt, Call, CallBrief
from control_plane.db.session import session_scope
from control_plane.events.types import EventType
from control_plane.jobs import ClaimedJob
from control_plane.leads import calls as leads
from control_plane.metering import llm
from control_plane.tenancy.queries import get_scoped
from control_plane.tenancy.scope import require_tenant_scope
from core.config.enums import AnalysisStatus
from core.config.schemas import AgentConfig
from core.engine.analysis import analysis_request, parse_analysis, transcript_text
from core.nlp.cards import mask_value
from core.utils.clock import system_clock

logger = logging.getLogger(__name__)


async def run_analysis_job(job: ClaimedJob) -> None:
    call_id, rev = job.payload["call_id"], int(job.payload["rev"])
    try:
        await analyse(call_id, rev)
    except llm.BudgetExceeded as exc:
        logger.warning("call %s: analysis skipped: %s", call_id, exc)
        await _set_status(call_id, rev, AnalysisStatus.SKIPPED)
    except Exception:
        if job.is_last_attempt:
            await _set_status(call_id, rev, AnalysisStatus.FAILED)
        raise


async def analyse(call_id: str, rev: int) -> None:
    async with session_scope() as session:
        call = await get_scoped(session, Call, call_id)
        if call is None or call.analysis_rev != rev or call.analysis_status == AnalysisStatus.DONE:
            return
        config = await _config(session, call)
        text = transcript_text(call.transcript or [])
        attempt = await get_scoped(session, BriefAttempt, call.attempt_id) if call.attempt_id else None
        pool = await lifecycle.usage_pool(session, call, attempt)
        # A phone call that may have been with a customer (§11.2 B3).
        lead = bool(call.phone_number) and await leads.excluded(session, call) is None
    if not text:
        await _set_status(call_id, rev, AnalysisStatus.SKIPPED)
        return

    messages, max_tokens = analysis_request(config, text, lead=lead)
    client = llm.MeteredLLM(require_tenant_scope(), pool, purpose="analysis")
    # Stable ids: running the job again rewrites its ledger rows. The second try
    # has more room to think, and is not bound to say the same.
    request_id = f"analyze:{call_id}:{rev}"
    for name, room, temperature in ((request_id, max_tokens, 0.0), (f"{request_id}:again", 2 * max_tokens, 0.3)):
        reply = await client.generate(
            messages, max_tokens=room, temperature=temperature, request_id=name,
            response_format={"type": "json_object"},
        )
        result = parse_analysis(reply.text, list(config.capture_fields))
        if "note" not in result:
            break
    else:
        logger.warning("call %s: the analysis was unusable: %s", call_id, result["note"])
        await _set_status(call_id, rev, AnalysisStatus.FAILED)
        return
    await _store(call_id, rev, result)


async def _config(session, call: Call) -> AgentConfig:
    """The configuration the call ran with; the agent may have been edited since."""
    stored = ((call.call_metadata or {}).get("plan") or {}).get("agent_config")
    if not stored and call.agent_id:
        agent = await get_scoped(session, Agent, call.agent_id)
        stored = agent.config if agent else None
    config = AgentConfig.model_validate(stored or {"name": "deleted agent"})
    brief = await get_scoped(session, CallBrief, call.brief_id) if call.brief_id else None
    return analysis_config(config, load_spec(brief) if brief else None)


async def _store(call_id: str, rev: int, result: dict[str, Any]) -> None:
    async with session_scope() as session:
        call, attempt, brief = await lifecycle.lock_call(session, call_id)
        if call is None or call.analysis_rev != rev:
            return
        result = mask_value(result)
        call.summary = result["summary"]
        call.outcome = result["outcome"]
        call.sentiment = result["sentiment"]
        follow_up = {"follow_up": result["follow_up"]} if result["follow_up"] else {}
        call.extracted = {**result["extracted"], **follow_up}
        if "lead" in result:  # not in ``extracted``, which describes the contact
            call.call_metadata = {**(call.call_metadata or {}), leads.SIGNALS_KEY: result["lead"]}
        call.analysis_status = AnalysisStatus.DONE
        await lifecycle.update_contact(session, call, count=False)
        now = system_clock.now()
        await lifecycle.emit_call_event(
            session,
            EventType.CALL_ANALYZED,
            call,
            at=now,
            summary=call.summary,
            outcome=call.outcome,
            sentiment=call.sentiment,
            captured=result["extracted"],
            next_action=result["follow_up"] or None,
        )
        await lifecycle.settle_analysed(session, call, attempt, brief, now=now)


async def give_up(call_id: str, rev: int) -> bool:
    """The job died without a word. The call is over, so its brief must be too."""
    async with session_scope() as session:
        call, attempt, brief = await lifecycle.lock_call(session, call_id)
        if call is None or call.analysis_rev != rev or call.analysis_status != AnalysisStatus.PENDING:
            return False
        call.analysis_status = AnalysisStatus.FAILED
        await lifecycle.settle_analysed(session, call, attempt, brief, now=system_clock.now())
        return True


async def _set_status(call_id: str, rev: int, status: AnalysisStatus) -> None:
    async with session_scope() as session:
        call, attempt, brief = await lifecycle.lock_call(session, call_id)
        if call is not None and call.analysis_rev == rev:
            call.analysis_status = status
            await lifecycle.settle_analysed(session, call, attempt, brief, now=system_clock.now())
