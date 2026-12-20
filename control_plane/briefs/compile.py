"""Brief → :class:`~core.briefs.plan.CallPlan` (ARCHITECTURE §4.4).

:func:`compile_call_plan` is **pure**; its signature was frozen in W0-1.
:func:`plan_for` loads the rows and calls it, or returns the plan that
``services.calls.launch`` compiled when the call was made.

``metadata.transfer_policy.labels`` says where the call may be transferred; the
gate decides again when it happens (§6.6). ``transfer_targets`` stays empty until
the worker reads it.
"""

from __future__ import annotations

from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.briefs.presets import AGREE_PRICE, FORBIDDEN, rules_for
from control_plane.briefs.wording import REMINDER_FACT, daily_opening, disclosure, reminder_opening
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
from control_plane.services.plans import facts_for, runnable_config, with_call_rules, without_plan
from control_plane.tenancy.queries import get_scoped
from core.briefs.contract import PERSONAL_KINDS, BriefCreate, PersonaOverride, Purpose
from core.briefs.daily import DAILY_PRESETS, EVENING, MORNING
from core.briefs.plan import CallGuards, CallPlan
from core.config.enums import Principal, TrustLevel
from core.config.schemas import AgentConfig, RuntimeOverrides, ToolConfig, merge_variables
from core.config.settings import get_settings
from core.engine.tools import BUILTIN_TOOL_CONFIGS
from core.engine.tools.builtins import briefing, snooze

#: The contract's ceiling (``CallPlan.max_duration_s``).
MAX_PLAN_S = 900

#: How long a call of a workspace that is not approved may last.
UNAPPROVED_MAX_S = 300
#: Offered on every call: an agent must be able to end it, and to say what day it is.
_ALWAYS = ("end_call", "get_current_time")
_TRANSFER = "transfer_call"

#: A phone call must offer a way out (§6.3). ``opt_out`` is the worker's (F3).
_OPT_OUT = (
    '"Stop calling": ask whether all calls to this number should stop. After a clear yes, call opt_out; '
    "if you have no such tool, say the request is passed on. Then say goodbye."
)


_DAILY = (
    "The opening line has asked whether it is them. As soon as they answer, call daily_briefing, whatever they "
    "said; it gives you what to tell. Until it does, say nothing about their day and use no other tool. If they "
    "want it later, call snooze. After telling it, ask if there is anything to add, and note, add or set what "
    "they say. Then one friendly line and end_call."
)
#: What to do in a call to oneself, after its opening line (§11.1 P5, P6). By preset or kind.
_SCRIPTS = {
    MORNING: _DAILY,
    EVENING: _DAILY,
    "wakeup": (
        "Find out that they are awake: a hello or a murmur is not enough. Ask something short that needs an "
        "answer, such as what they have to do first today. If they want more sleep, call snooze. "
        "If they are awake, or tell you to stop, do not argue: call reminder_done, one friendly line, then end_call."
    ),
    "reminder": (
        "The opening line has said the reminder. If they did it or will do it now, call reminder_done. If they "
        "want it later, call snooze. Then one friendly line and end_call. Do not start another subject."
    ),
}


class CannotCompile(Exception):
    """The brief cannot become a call, now or later. ``code`` is its failure reason."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code = code


def unreadable(exc: ValueError) -> str:
    """Which fields are wrong, for logs and ``calls.error``: never what they contain."""
    if not isinstance(exc, ValidationError):
        return type(exc).__name__
    found = exc.errors(include_url=False, include_input=False, include_context=False)
    # Deeper parts of a location may be keys that the owner chose.
    return ", ".join(sorted({f"{'.'.join(map(str, e['loc'][:2])) or 'spec'} ({e['type']})" for e in found}))[:300]


def _line(text: str | None) -> str:
    """One line: a name from a CRM import must not start a section of its own."""
    return " ".join((text or "").split())


def _context(spec: BriefCreate, owner: str, *, to_self: bool, can_transfer: bool) -> str:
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
        if not _may_agree(spec):
            hard.append("you may not close a deal at any price: note their last offer and say it will be passed on")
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
        how = "transfer the call" if can_transfer else "take a message and promise a call back"
        lines.append(f"Escalate ({how}) when: " + "; ".join(map(_line, limits.escalate_when)))
    if spec.success_criteria:
        lines.append(f"Success means: {_line(spec.success_criteria.description)}")
    if spec.capture.fields:
        wanted = "; ".join(f"{f.name} ({f.type}) {_line(f.description)}".strip() for f in spec.capture.fields)
        lines.append(f"Capture: {wanted}")
    lines += rules_for(spec.preset)
    if not to_self:
        lines.append(_OPT_OUT)
    elif script := _SCRIPTS.get(spec.preset or "") or _SCRIPTS.get(spec.kind):
        lines.append(script)
    return "\n".join(lines)


def _may_agree(spec: BriefCreate) -> bool:
    """Whether the agent may close a deal. A bargaining brief has to say so."""
    return spec.preset != "bargain" or AGREE_PRICE in spec.constraints.authority


def _guards(spec: BriefCreate) -> CallGuards:
    """What code keeps the agent from saying. A worker refuses a guard it cannot enforce."""
    limits = spec.constraints
    price = {**limits.price.model_dump(mode="json"), "may_agree": _may_agree(spec)} if limits.price else None
    return CallGuards(
        price=price,
        must_not_say=list(dict.fromkeys([*limits.must_not_say, *FORBIDDEN.get(spec.preset or "", ())])),
        no_card_details=spec.kind == "scheduled_intent",
    )


def _with_persona(config: AgentConfig, persona: PersonaOverride | None, language: str | None) -> AgentConfig:
    persona = persona or PersonaOverride()
    spoken = persona.language or language
    config = RuntimeOverrides(
        voice_id=persona.voice_id, input_language=spoken, output_language=spoken
    ).apply(config)
    changes: dict[str, Any] = {"name": persona.name, "speaking_style": persona.speaking_style}
    data = {**config.model_dump(), **{k: v for k, v in changes.items() if v}}
    return AgentConfig.model_validate(data)


def _transfer_labels(
    spec: BriefCreate, config: AgentConfig, workspace: Workspace, caller_id: PhoneNumber | None, *, to_self: bool
) -> list[str]:
    """Where this call may be transferred to, by label (§6.6)."""
    if spec.kind in PERSONAL_KINDS:
        return []
    labels = ["owner"] if spec.constraints.escalation_phone_id else []
    registered = caller_id is not None and caller_id.registered_at is not None
    if config.transfer_number and registered and workspace.trust_level == TrustLevel.APPROVED:
        labels.append("front_desk")
    return [*labels, "helpline"] if to_self else labels


def _with_tools(config: AgentConfig, *, can_transfer: bool, own: tuple[ToolConfig, ...] = ()) -> AgentConfig:
    """The agent's tools, as far as this call may use them, those every call needs, and ``own``.

    The owner's connector tools are added by :func:`plan_for`.
    """
    tools = [t for t in config.tools if can_transfer or not (t.kind == "builtin" and t.name == _TRANSFER)]
    present = {tool.name for tool in tools}
    tools += [BUILTIN_TOOL_CONFIGS[name] for name in _ALWAYS if name not in present]
    if own:
        names = {tool.name for tool in own}
        tools = [*(t for t in tools if t.name not in names), *own]
    return config.model_copy(update={"tools": tools})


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
    transfers_enabled: bool = True,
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
    config.variables = merge_variables(
        config.variables, {k: v for k, v in contact_facts.items() if v}, spec.context.facts
    )
    spec.target.name = contact_facts["name"] or None
    labels = _transfer_labels(spec, config, workspace, caller_id, to_self=to_self) if transfers_enabled else []
    reminds = to_self and spec.kind in PERSONAL_KINDS
    daily = reminds and spec.preset in DAILY_PRESETS
    own = (snooze.CONFIG, briefing.CONFIG if daily else snooze.DONE_CONFIG) if reminds else ()
    config = _with_tools(config, can_transfer=bool(labels), own=own)
    can_transfer = any(tool.name == _TRANSFER for tool in config.tools)

    first_message = None
    if daily:
        # The plan's own message: it cannot be talked over, and the answer to it counts.
        first_message = daily_opening(config.language.output_language, preset=spec.preset, owner=owner)
    elif reminds:
        opening = reminder_opening(
            config.language.output_language, kind=spec.kind, text=_line(spec.context.facts.get(REMINDER_FACT))
        )
        config = config.model_copy(update={"first_message": opening or config.first_message})
    if (limits.disclose_ai and not daily) or not to_self:
        first_message = disclosure(
            config.language.output_language, name=config.name, owner=owner, recording=limits.recording_notice
        )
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
            min(
                limits.max_duration_s, config.max_call_duration_s, max_call_seconds,
                MAX_PLAN_S if workspace.trust_level == TrustLevel.APPROVED else UNAPPROVED_MAX_S,
            ),
            30,
        ),
        extra_context=_context(spec, owner, to_self=to_self, can_transfer=can_transfer),
        guards=_guards(spec),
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
            "transfer_policy": {"labels": labels, "escalate_when": limits.escalate_when},
        },
    )


async def _agent(
    session: AsyncSession, brief: CallBrief, profile: UserProfile | None, *, may_be_off: bool
) -> Agent:
    """``may_be_off``: as in the gate, its owner may try it on their own phone."""
    agent_id = brief.agent_id or (profile.personal_agent_id if profile else None)
    agent = await get_scoped(session, Agent, agent_id) if agent_id else None
    if agent is None or not (agent.is_active or may_be_off):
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
    agent = await _agent(
        session, brief, profile, may_be_off=purpose == "personal_self" and brief.kind == "scheduled_intent"
    )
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
                transfers_enabled=get_settings().transfers_enabled,
            )
        config = AgentConfig.model_validate(plan.agent_config)
    except ValueError as exc:  # pydantic's ValidationError is one, and quotes its input
        raise CannotCompile("INVALID_BRIEF", f"the brief cannot be read: {unreadable(exc)}") from None
    # Checked when it dials: the owner may have stopped being an admin since.
    config = await runnable_config(session, workspace, config)
    config = with_call_rules(config)
    if not stored:  # launch() has added them
        config = await with_connector_tools(session, call, config)
        if facts := await facts_for(session, agent.id):
            plan.extra_context = "\n\n".join(filter(None, (plan.extra_context, facts)))
    plan.agent_config = config.model_dump(mode="json")
    call.call_metadata = {**without_plan(call.call_metadata), "plan": plan.model_dump(mode="json")}
    return plan


__all__ = ["CannotCompile", "caller_id_for", "compile_call_plan", "plan_for", "unreadable"]
