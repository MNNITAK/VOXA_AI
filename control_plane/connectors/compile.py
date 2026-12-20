"""Connector tools for one call's plan (ARCHITECTURE §7.2).

Only offers what the executor could allow: tools of this workspace's connected
accounts, minus what the person on the call may not use and what the user
switched off. This keeps the prompt small; it is not the security check, which
the executor makes again for every request.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.connectors import accounts, policy
from control_plane.connectors.base import PolicyMode, RiskTier
from control_plane.db.models import Call, KnowledgeSource, ToolPolicy, UserProfile, Workspace
from control_plane.tenancy import with_scope
from core.config.enums import Principal
from core.config.schemas import AgentConfig, ToolConfig
from core.engine.tools.builtins import confirm, pin

logger = logging.getLogger(__name__)

#: A model that repeats a tool instead of calling ``confirm_action`` makes it do
#: the same work, so it gets the same time: check the answer, then run.
TIMEOUT_MS = confirm.CONFIG.timeout_ms

#: TEMPORARY(W0-4): the engine runs connector tools once ``ToolConfig`` has these
#: fields (fix/w0-engine-followups). Until then none are offered.
ENGINE_READY = {"json_schema", "connector_tool"} <= set(ToolConfig.model_fields)


#: For the callers of a business: look in its documents, or have it call back.
_FOR_BUSINESS = frozenset({"knowledge.search", "callback.request"})


async def _own_assistant_without_documents(session: AsyncSession, call: Call) -> bool:
    """The user talks to their own assistant, and has given it nothing to look things up in."""
    if not call.principal_user_id or not call.agent_id or call.principal != Principal.USER:
        return False
    own = await session.scalar(
        select(UserProfile.personal_agent_id).where(
            UserProfile.workspace_id == call.workspace_id, UserProfile.user_id == call.principal_user_id
        )
    )
    if own != call.agent_id:
        return False
    documents = select(KnowledgeSource.id).where(
        KnowledgeSource.workspace_id == call.workspace_id,
        or_(KnowledgeSource.agent_id.is_(None), KnowledgeSource.agent_id == call.agent_id),
    )
    return await session.scalar(documents.limit(1)) is None


async def tool_configs(session: AsyncSession, call: Call, config: AgentConfig) -> list[dict[str, Any]]:
    """``ToolConfig`` fields of every connector tool to offer, plus the builtins they need."""
    with with_scope(call.workspace_id, user_id=call.principal_user_id):
        await accounts.ensure_internal(session, user_id=call.principal_user_id)
        found = accounts.tools_of(await accounts.list_accounts(session))
        if not found:
            return []
        policies = (
            (await session.execute(select(ToolPolicy).where(ToolPolicy.workspace_id == call.workspace_id)))
            .scalars()
            .all()
        )
        timezone = await session.scalar(select(Workspace.timezone).where(Workspace.id == call.workspace_id))
        has_pin = False
        if call.principal_user_id:
            has_pin = bool(
                (
                    await session.execute(
                        select(UserProfile.pin_hash).where(
                            UserProfile.user_id == call.principal_user_id,
                            UserProfile.workspace_id == call.workspace_id,
                        )
                    )
                ).scalar_one_or_none()
            )

        own_assistant = await _own_assistant_without_documents(session, call)

    configs: list[dict[str, Any]] = []
    confirmable = False
    for name, bound in sorted(found.items()):
        mode = policy.mode_for(bound.tool, bound.connector.id, policies)
        if mode is PolicyMode.NEVER or policy.principal_denial(
            bound.tool, bound.account, call, config.third_party_tools
        ):
            continue
        if own_assistant and name in _FOR_BUSINESS:
            continue
        tool = policy.for_agent(bound.tool, bound.account, call, config, timezone)
        if tool is None:
            continue
        # "auto" can still turn into a confirmation mid-call.
        confirmable |= mode is PolicyMode.CONFIRM or bound.tool.tier.requires_readback
        configs.append(
            {
                "kind": "connector",
                "name": name,
                "connector_tool": name,
                "description": tool.description,
                "json_schema": tool.parameters,
                "timeout_ms": TIMEOUT_MS,
                # The read-back follows at once; "let me check" before it is noise.
                "filler_phrase": None
                if mode is PolicyMode.CONFIRM or bound.tool.tier is RiskTier.MONEY
                else "One moment while I check that.",
            }
        )
    if confirmable:
        configs.append(confirm.CONFIG.model_dump(mode="json"))
    if configs and has_pin:
        configs.append(pin.CONFIG.model_dump(mode="json"))
    return configs


async def with_connector_tools(session: AsyncSession, call: Call, config: AgentConfig) -> AgentConfig:
    """``config`` plus this call's connector tools. A problem here never costs the call."""
    if not ENGINE_READY:
        return config
    try:
        async with session.begin_nested():
            extra = await tool_configs(session, call, config)
    except Exception as exc:  # noqa: BLE001
        logger.error("call %s: no connector tools, compiling failed with %s", call.id, type(exc).__name__)
        return config
    if not extra:
        return config
    taken = {tool.name for tool in config.tools}
    added = [ToolConfig.model_validate(c) for c in extra if c["name"] not in taken]
    return config.model_copy(update={"tools": [*config.tools, *added]})
