"""The plan a worker fetches for a call that has no brief.

TEMPORARY(W0-3/F2): brief attempts get their plan from
``control_plane.briefs.compile.compile_call_plan``. Phone calls placed by the
legacy ``launch()``, browser calls and inbound calls have no brief, so their
:class:`~core.briefs.plan.CallPlan` is built here from the agent's config.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.connectors.compile import with_connector_tools
from control_plane.db.models import Call, User, Workspace
from control_plane.security.calltoken import mint_call_token
from control_plane.tenancy import system_scope
from core.briefs.plan import CallPlan
from core.config.schemas import AgentConfig, coerce_variables
from core.config.settings import get_settings
from core.engine.tools.builtins import opt_out, transfer

logger = logging.getLogger(__name__)


def without_plan(metadata: dict | None) -> dict:
    """``call_metadata`` as the operator supplied it, without the stored plan."""
    return {k: v for k, v in (metadata or {}).items() if k != "plan"}


async def runnable_config(
    session: AsyncSession, workspace: Workspace | None, config: AgentConfig
) -> AgentConfig:
    """``config`` without the tools its workspace may not run.

    Webhook tools make our worker send requests wherever their author says, so
    only a platform admin's workspace has them. Saving one is refused in
    ``api/agents.py``; this also stops those saved earlier, and those of
    somebody who stopped being an admin. Every way of compiling a plan must go
    through here.
    """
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


async def attach_plan(session: AsyncSession, call: Call, config: AgentConfig) -> str:
    """Store the call's plan on its row and return a fresh call token.

    The caller must commit before handing the token to anyone: the worker
    looks the call up from another connection.
    """
    workspace = (
        await session.execute(select(Workspace).where(Workspace.id == call.workspace_id))
    ).scalar_one_or_none()
    config = await runnable_config(session, workspace, config)
    metadata = without_plan(call.call_metadata)
    config = with_call_rules(config) if call.phone_number else without_transfers(config)
    config = await with_connector_tools(session, call, config)

    plan = CallPlan(
        call_id=call.id,
        workspace_id=call.workspace_id,
        direction=str(call.direction),
        purpose="service",
        timezone=(workspace.timezone if workspace else None) or get_settings().default_timezone,
        # A browser call has nobody to dial.
        phone=call.phone_number or "",
        agent_config=config.model_dump(mode="json"),
        variables=coerce_variables(call.variables or {}),
        max_duration_s=min(config.max_call_duration_s, 900),
        metadata=metadata,
    )
    token, token_hash = mint_call_token()
    call.call_metadata = {**metadata, "plan": plan.model_dump(mode="json")}
    call.call_token_hash = token_hash
    return token
