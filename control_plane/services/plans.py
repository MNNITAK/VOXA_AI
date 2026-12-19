"""The plan a worker fetches for a call that was made from an agent.

``launch()``, browser calls and inbound calls start from an agent's config and
not from a brief's spec, so their :class:`~core.briefs.plan.CallPlan` is built
here. Other briefs get theirs from ``control_plane.briefs.compile``.
"""

from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.connectors.compile import with_connector_tools
from control_plane.db.models import Call, User, Workspace
from control_plane.knowledge.search import approved_facts
from control_plane.security.calltoken import mint_call_token
from control_plane.tenancy import system_scope, with_scope
from core.briefs.plan import CallPlan
from core.config.schemas import AgentConfig, coerce_variables
from core.config.settings import get_settings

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
    config = await with_connector_tools(session, call, config)
    with with_scope(call.workspace_id):
        facts = await facts_for(session, call.agent_id)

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
        extra_context=facts,
        metadata=metadata,
    )
    token, token_hash = mint_call_token()
    call.call_metadata = {**metadata, "plan": plan.model_dump(mode="json")}
    call.call_token_hash = token_hash
    return token
