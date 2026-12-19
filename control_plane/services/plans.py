"""The plan a worker fetches for a call that was made from an agent.

``launch()``, browser calls and inbound calls start from an agent's config and
not from a brief's spec, so their :class:`~core.briefs.plan.CallPlan` is built
here. Other briefs get theirs from ``control_plane.briefs.compile``.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Call, User, UserProfile, Workspace
from control_plane.knowledge.search import approved_facts
from control_plane.security.calltoken import mint_call_token
from control_plane.tenancy import system_scope, with_scope
from core.briefs.plan import CallGuards, CallPlan
from core.config.enums import Principal
from core.config.schemas import AgentConfig, coerce_variables, with_stt_backup
from core.config.settings import get_settings
from core.engine.tools.builtins import opt_out, transfer

logger = logging.getLogger(__name__)


def without_plan(metadata: dict | None) -> dict:
    """``call_metadata`` as the operator supplied it, without the stored plan."""
    return {k: v for k, v in (metadata or {}).items() if k != "plan"}


async def runnable_config(
    session: AsyncSession, workspace: Workspace | None, config: AgentConfig
) -> AgentConfig:
    """``config`` with an STT backup, and without the tools its workspace may not run.

    Webhook tools make our worker send requests wherever their author says, so
    only a platform admin's workspace has them. Saving one is refused in
    ``api/agents.py``; this also stops those saved earlier, and those of
    somebody who stopped being an admin. Every way of compiling a plan must go
    through here.
    """
    config = with_stt_backup(config)
    if not any(tool.kind == "webhook" for tool in config.tools):
        return config
    owner = workspace.owner_user_id if workspace else None
    if owner is None and get_settings().open_access:
        return config  # local development with no sign-in
    # An inbound or scheduled call has no user in scope, hence the system scope.
    # It reads this one flag.
    with session.no_autoflush, system_scope("plans.webhook_owner"):
        is_admin = owner is not None and (
            await session.execute(select(User.is_platform_admin).where(User.id == owner))
        ).scalar_one_or_none()
    if is_admin:
        return config
    logger.warning("workspace %s may not run webhook tools; left out", workspace and workspace.id)
    return config.model_copy(
        update={"tools": [tool for tool in config.tools if tool.kind != "webhook"]}
    )


#: Goes before the owner's approved text.
_FACTS = (
    "## Facts about the business, approved by its owner\n"
    "Say amounts, dates, times and names exactly as written here. If a caller asks for something that is "
    "neither here nor found by a look-up, do not guess: offer to confirm it and call back."
)


async def facts_for(session: AsyncSession, agent_id: str | None) -> str | None:
    """The part of a plan's ``extra_context`` with the agent's approved fact sheet (§11.2 B1)."""
    facts = await approved_facts(session, agent_id) if agent_id else None
    return f"{_FACTS}\n{facts}" if facts else None


#: The operator's own text may still promise one.
NO_TRANSFERS = (
    "You cannot transfer or connect this call to anybody, whatever else these instructions say. Never "
    "offer it or say you are doing it. If the caller wants to speak to a person, say that you cannot "
    "connect them now, and offer to take a message or to arrange a callback."
)


def without_transfers(config: AgentConfig) -> AgentConfig:
    """``config`` for an agent that knows it cannot transfer, while transfers are off (§6.6)."""
    if get_settings().transfers_enabled or NO_TRANSFERS in config.conversation_instructions:
        return config
    tools = [t for t in config.tools if not (t.kind == "builtin" and t.name == transfer.CONFIG.name)]
    said = f"{config.conversation_instructions}\n{NO_TRANSFERS}".strip()
    return config.model_copy(update={"tools": tools, "conversation_instructions": said})


def with_call_rules(config: AgentConfig) -> AgentConfig:
    """``config`` with the tools a phone call must have in our form (§6.3, §6.6).

    Every way of compiling a plan for a phone call must go through here: the
    person called can always opt out, and a ``transfer_call`` saved before
    destinations were labels does not ask the model for a number.
    """
    config = without_transfers(config)
    tools = []
    for tool in config.tools:
        if tool.name == opt_out.NAME:
            continue
        if tool.kind == "builtin" and tool.name == transfer.CONFIG.name:
            fixed = {"parameters": transfer.CONFIG.parameters, "timeout_ms": transfer.CONFIG.timeout_ms}
            tool = tool.model_copy(update=fixed)
        tools.append(tool)
    return config.model_copy(update={"tools": [*tools, opt_out.CONFIG]})


async def compile_config(
    session: AsyncSession, call: Call, config: AgentConfig, workspace: Workspace | None = None, *,
    connectors: bool = True,
) -> AgentConfig:
    """``config`` as this call may run it: no tools its workspace may not have, those
    every phone call needs, and the connector tools of whoever it is with."""
    workspace = workspace or await _workspace(session, call)
    config = await runnable_config(session, workspace, config)
    config = with_call_rules(config) if call.phone_number else without_transfers(config)
    # Voxa's info agent answers strangers: it looks up nothing and leaves no tasks.
    if (call.call_metadata or {}).get("route") == "info":
        connectors = False
    if not connectors:
        return config
    # Imported here: the assistant's own tools make briefs, which make calls, which come here.
    from control_plane.connectors.compile import with_connector_tools

    return await with_connector_tools(session, call, config)


async def _workspace(session: AsyncSession, call: Call) -> Workspace | None:
    return (
        await session.execute(select(Workspace).where(Workspace.id == call.workspace_id))
    ).scalar_one_or_none()


async def _own_zone(session: AsyncSession, call: Call) -> str | None:
    """Where the user on the call lives, for "now" and "tomorrow". None for anybody else."""
    if not call.principal_user_id:
        return None
    query = select(UserProfile.timezone).where(UserProfile.user_id == call.principal_user_id)
    return (await session.execute(query)).scalar_one_or_none()


async def attach_plan(session: AsyncSession, call: Call, config: AgentConfig, *, pin_first: bool = False) -> str:
    """Store the call's plan on its row and return a fresh call token.

    ``pin_first``: nothing of the user's is in it, not even which accounts they have
    connected, and the worker asks for the PIN at once.

    The caller must commit before handing the token to anyone: the worker
    looks the call up from another connection.
    """
    workspace = await _workspace(session, call)
    metadata = without_plan(call.call_metadata)
    config = await compile_config(session, call, config, workspace, connectors=not pin_first)
    facts = None
    if not pin_first:
        with with_scope(call.workspace_id):
            facts = await facts_for(session, call.agent_id)

    plan = CallPlan(
        call_id=call.id,
        workspace_id=call.workspace_id,
        user_id=call.principal_user_id,
        principal=call.principal or Principal.THIRD_PARTY,
        direction=str(call.direction),
        purpose="service",
        timezone=await _own_zone(session, call)
        or (workspace.timezone if workspace else None)
        or get_settings().default_timezone,
        # A browser call has nobody to dial.
        phone=call.phone_number or "",
        agent_config=config.model_dump(mode="json"),
        variables=coerce_variables(call.variables or {}),
        max_duration_s=min(config.max_call_duration_s, 900),
        extra_context=facts,
        guards=CallGuards(pin_required=pin_first),
        metadata=metadata,
    )
    token, token_hash = mint_call_token()
    call.call_metadata = {**metadata, "plan": plan.model_dump(mode="json")}
    call.call_token_hash = token_hash
    return token
