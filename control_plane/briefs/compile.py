"""Brief → :class:`~core.briefs.plan.CallPlan` (ARCHITECTURE §4.4).

:func:`compile_call_plan` is **pure**; its signature was frozen in W0-1.
:func:`plan_for` loads the rows and calls it, or returns the plan that
``services.calls.launch`` compiled when the call was made.

Not here yet: transfer targets (F3).
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.connectors.compile import with_connector_tools
from control_plane.db.models import (
    Agent,
    BriefAttempt,
    Call,
    CallBrief,
    Contact,
    PhoneNumber,
    UserProfile,
    Workspace,
)
from control_plane.services.plans import runnable_config, without_plan
from control_plane.tenancy.queries import get_scoped
from core.briefs.contract import PERSONAL_KINDS, BriefCreate, PersonaOverride, Purpose
from core.briefs.plan import CallGuards, CallPlan
from core.config.enums import Principal
from core.config.schemas import AgentConfig, RuntimeOverrides
from core.config.settings import get_settings

#: The contract's ceiling (``CallPlan.max_duration_s``).
MAX_PLAN_S = 900

_DISCLOSURE = {
    "en": "Hello, this is {name}, an AI assistant calling on behalf of {owner}.",
    "hi": "नमस्ते, मैं {name} हूँ, {owner} की ओर से बात कर रही एक AI असिस्टेंट।",
}
_RECORDING = {"en": " This call may be recorded.", "hi": " यह कॉल रिकॉर्ड की जा सकती है।"}


class CannotCompile(Exception):
    """The brief cannot become a call, now or later. ``code`` is its failure reason."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code


def _line(text: str | None) -> str:
    """One line: a name from a CRM import must not start a section of its own."""
    return " ".join((text or "").split())


def _context(spec: BriefCreate, owner: str) -> str:
    limits = spec.constraints
    who = _line(spec.target.name) or "the person who answers"
    lines = [
        "# This call (authoritative)",
        f"You are calling {who} on behalf of {owner}. Kind: {spec.kind}"
        + (f"/{spec.preset}." if spec.preset else "."),
        f"Objective: {spec.objective.strip()}",
    ]
    facts = [f"- {_line(k)}: {_line(v)}" for k, v in spec.context.facts.items()]
    if spec.context.text:
        facts.append(spec.context.text.strip())
    if facts:
        lines += ["Known facts (only these; never invent):", *facts]
    hard = []
    if limits.price is not None:
        price = limits.price
        word = "more" if price.side == "buyer" else "less"
        hard.append(f"aim for {price.target} {price.currency}, never agree to {word} than {price.walk_away}")
    if limits.authority:
        hard.append("only commit to: " + "; ".join(map(_line, limits.authority)))
    if limits.must_not_say:
        hard.append("never say: " + "; ".join(map(_line, limits.must_not_say)))
    lines.append(
        "Hard limits: " + "".join(f"{limit}. " for limit in hard)
        + 'For anything else say "I will confirm and call back".'
    )
    if limits.tone:
        lines.append(f"Tone: {_line(limits.tone)}")
    if limits.escalate_when:
        lines.append("Escalate when: " + "; ".join(map(_line, limits.escalate_when)))
    if spec.success_criteria:
        lines.append(f"Success means: {_line(spec.success_criteria.description)}")
    if spec.capture.fields:
        wanted = "; ".join(f"{f.name} ({f.type}) {_line(f.description)}".strip() for f in spec.capture.fields)
        lines.append(f"Capture: {wanted}")
    return "\n".join(lines)


def _with_persona(config: AgentConfig, persona: PersonaOverride | None, language: str | None) -> AgentConfig:
    persona = persona or PersonaOverride()
    spoken = persona.language or language
    config = RuntimeOverrides(
        voice_id=persona.voice_id, input_language=spoken, output_language=spoken
    ).apply(config)
    changes: dict[str, Any] = {"name": persona.name, "speaking_style": persona.speaking_style}
    data = {**config.model_dump(), **{k: v for k, v in changes.items() if v}}
    return AgentConfig.model_validate(data)


def compile_call_plan(
    brief: CallBrief,
    attempt: BriefAttempt,
    agent: Agent,
    contact: Contact | None,
    profile: UserProfile | None,
    caller_id: PhoneNumber | None,
    *,
    workspace: Workspace,
    effective_purpose: Purpose,
    max_call_seconds: int,
) -> CallPlan:
    """Everything the worker needs for this attempt. Raises ValueError on a bad spec."""
    spec = BriefCreate.model_validate(brief.spec)
    limits = spec.constraints
    to_self = effective_purpose == "personal_self"
    personal = to_self or spec.kind in PERSONAL_KINDS
    owner = _line((profile.display_name if profile and personal else None) or workspace.name)
    contact_facts = {"name": _line(spec.target.name or brief.target_name or (contact.name if contact else ""))}

    language = spec.target.language or brief.target_language or (contact.language if contact else None)
    config = _with_persona(AgentConfig.model_validate(agent.config), spec.persona_override, language)
    config.variables = {
        **config.variables, **{k: v for k, v in contact_facts.items() if v}, **spec.context.facts,
    }
    spec.target.name = contact_facts["name"] or None

    first_message = None
    if limits.disclose_ai or not to_self:
        tongue = "hi" if config.language.output_language.startswith("hi") else "en"
        first_message = _DISCLOSURE[tongue].format(name=config.name, owner=owner)
        if limits.recording_notice:
            first_message += _RECORDING[tongue]
        if config.first_message:
            first_message += f" {config.first_message}"

    timezone = spec.target.timezone or brief.target_timezone or brief.tz or spec.schedule.timezone
    principal = Principal.USER if to_self else Principal.THIRD_PARTY
    return CallPlan(
        call_id=attempt.call_id or "",
        workspace_id=brief.workspace_id,
        user_id=brief.user_id,
        brief_id=brief.id,
        attempt_id=attempt.id,
        kind=spec.kind,
        preset=spec.preset,
        purpose=effective_purpose,
        principal=principal,
        timezone=timezone,
        phone=brief.target_phone,
        caller_id_number_id=caller_id.id if caller_id else None,
        caller_id_e164=caller_id.e164 if caller_id else None,
        outbound_trunk_id=caller_id.outbound_trunk_id if caller_id else None,
        agent_config=config.model_dump(mode="json"),
        variables=config.variables,
        first_message=first_message,
        max_duration_s=max(
            min(limits.max_duration_s, config.max_call_duration_s, max_call_seconds, MAX_PLAN_S), 30
        ),
        extra_context=_context(spec, owner),
        # A worker refuses a guard it cannot enforce, so the price line fails closed.
        guards=CallGuards(price=limits.price.model_dump(mode="json") if limits.price else None),
        metadata={
            "workspace_id": brief.workspace_id,
            "user_id": brief.user_id,
            "brief_id": brief.id,
            "attempt_id": attempt.id,
            "kind": spec.kind,
            "preset": spec.preset,
            "purpose": effective_purpose,
            "principal": str(principal),
            "timezone": timezone,
        },
    )


async def _agent(session: AsyncSession, brief: CallBrief, profile: UserProfile | None) -> Agent:
    agent_id = brief.agent_id or (profile.personal_agent_id if profile else None)
    agent = await get_scoped(session, Agent, agent_id) if agent_id else None
    if agent is None or not agent.is_active:
        raise CannotCompile("AGENT_NOT_READY", "the agent of this call was deleted or switched off")
    return agent


async def caller_id_for(session: AsyncSession, brief: CallBrief) -> PhoneNumber | None:
    """The workspace's own registered number. None is the shared one, which only
    calls to yourself may use (A4); the gate enforces that."""
    if brief.requested_purpose == "personal_self":
        return None
    found = await session.execute(
        select(PhoneNumber)
        .where(
            PhoneNumber.workspace_id == brief.workspace_id,
            PhoneNumber.registered_at.is_not(None),
            PhoneNumber.outbound_trunk_id.is_not(None),
            PhoneNumber.is_active,
            PhoneNumber.is_shared.is_(False),
        )
        .order_by((PhoneNumber.agent_id == brief.agent_id).desc().nulls_last(), PhoneNumber.created_at)
        .limit(1)
    )
    return found.scalar_one_or_none()


async def plan_for(
    session: AsyncSession,
    call: Call,
    attempt: BriefAttempt,
    brief: CallBrief,
    contact: Contact | None,
    caller_id: PhoneNumber | None,
    *,
    purpose: Purpose,
) -> CallPlan:
    """The plan of one attempt, ready to store. Raises :class:`CannotCompile`."""
    workspace = (
        await session.execute(select(Workspace).where(Workspace.id == brief.workspace_id))
    ).scalar_one()
    profile = (await session.execute(select(UserProfile))).scalar_one_or_none()
    agent = await _agent(session, brief, profile)
    stored = (call.call_metadata or {}).get("plan")
    try:
        if stored:
            plan = CallPlan.model_validate({**stored, "attempt_id": attempt.id, "purpose": purpose})
            if caller_id is not None:
                plan.caller_id_number_id, plan.caller_id_e164 = caller_id.id, caller_id.e164
                plan.outbound_trunk_id = caller_id.outbound_trunk_id
        else:
            plan = compile_call_plan(
                brief, attempt, agent, contact, profile, caller_id,
                workspace=workspace,
                effective_purpose=purpose,
                max_call_seconds=get_settings().max_call_seconds,
            )
        config = AgentConfig.model_validate(plan.agent_config)
    except ValueError as exc:  # pydantic's ValidationError is one
        raise CannotCompile("INVALID_BRIEF", f"the brief cannot be read: {exc}") from exc
    # Checked when it dials: the owner may have stopped being an admin since.
    config = await runnable_config(session, workspace, config)
    if not stored:  # launch() has added them
        config = await with_connector_tools(session, call, config)
    plan.agent_config = config.model_dump(mode="json")
    call.call_metadata = {**without_plan(call.call_metadata), "plan": plan.model_dump(mode="json")}
    return plan


__all__ = ["CannotCompile", "caller_id_for", "compile_call_plan", "plan_for"]
