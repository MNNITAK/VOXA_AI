"""Agent CRUD."""

from __future__ import annotations

import logging
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import Scope
from control_plane.api.schemas import AgentCreate, AgentOut, AgentUpdate
from control_plane.db.models import Agent, Call, UserProfile
from control_plane.db.session import get_session
from control_plane.services import credentials as credential_service
from control_plane.tenancy import require_tenant_scope
from control_plane.tenancy.queries import get_scoped, require_scoped
from core.config.prompt import build_first_message, build_system_prompt, missing_variables
from core.config.schemas import AgentConfig

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/agents", tags=["agents"])


def _check_tools(scope: Scope, config: dict[str, Any]) -> None:
    """Refuse webhook tools from anyone but an admin, on every way to save an agent.

    A webhook makes our servers send requests to an address its author picks.
    ``services.plans.runnable_config`` keeps any saved before this from running.
    """
    if scope.is_platform_admin:
        return
    if any(tool.get("kind") == "webhook" for tool in config.get("tools") or []):
        raise HTTPException(
            status.HTTP_403_FORBIDDEN,
            "Webhook tools are not available. Remove them from this agent to save it.",
        )


async def _with_readiness(session: AsyncSession, agent: Agent) -> AgentOut:
    """Attach whether this agent has usable credentials for every modality."""
    out = AgentOut.model_validate(agent)
    readiness = await credential_service.agent_readiness(session, agent.config or {})
    out.ready = readiness["ready"]
    # Which provider keys the platform holds is the admin's business (§2.2).
    if require_tenant_scope().is_admin:
        out.missing_credentials = readiness["missing_credentials"]
        out.warnings = readiness["warnings"]
    return out


@router.get("", response_model=list[AgentOut])
async def list_agents(
    include_inactive: bool = Query(default=True),
    session: AsyncSession = Depends(get_session),
) -> list[AgentOut]:
    query = select(Agent).order_by(Agent.updated_at.desc())
    if not include_inactive:
        query = query.where(Agent.is_active)
    rows = list((await session.execute(query)).scalars().all())
    return [await _with_readiness(session, agent) for agent in rows]


@router.post("", response_model=AgentOut, status_code=status.HTTP_201_CREATED)
async def create_agent(
    payload: AgentCreate, scope: Scope, session: AsyncSession = Depends(get_session)
) -> AgentOut:
    config = payload.config
    # Keep the display name and the name the agent uses on the call in sync;
    # two sources of truth here confuses operators immediately.
    config.name = payload.name

    data = config.model_dump(mode="json")
    _check_tools(scope, data)

    # The id is made from the key and the workspace, so a key says nothing about anybody else's.
    agent_id = str(uuid.uuid5(uuid.NAMESPACE_OID, f"{scope.workspace_id}:{payload.request_key}"))
    if payload.request_key is None:
        agent_id = str(uuid.uuid4())
    elif made := await get_scoped(session, Agent, agent_id):
        return await _with_readiness(session, made)

    agent = Agent(
        id=agent_id,
        is_active=payload.is_active,
        workspace_id=scope.workspace_id,
        name=payload.name,
        description=payload.description,
        config=data,
    )
    session.add(agent)
    await session.flush()
    logger.info("created agent %s (%s)", agent.name, agent.id)
    # Computed here too, not just on the list endpoint: returning the schema
    # default said ready=True for an agent that could not place a call, so the
    # UI showed a healthy agent right up until someone dialled it.
    return await _with_readiness(session, agent)


@router.get("/{agent_id}", response_model=AgentOut)
async def get_agent(agent_id: str, session: AsyncSession = Depends(get_session)) -> AgentOut:
    agent = await require_scoped(session, Agent, agent_id)
    return await _with_readiness(session, agent)


@router.patch("/{agent_id}", response_model=AgentOut)
async def update_agent(
    agent_id: str, payload: AgentUpdate, scope: Scope, session: AsyncSession = Depends(get_session)
) -> AgentOut:
    agent = await require_scoped(session, Agent, agent_id)

    if payload.name is not None:
        agent.name = payload.name
    if payload.description is not None:
        agent.description = payload.description
    if payload.is_active is not None:
        agent.is_active = payload.is_active
    if payload.config is not None:
        config = payload.config
        config.name = payload.name or agent.name
        data = config.model_dump(mode="json")
        _check_tools(scope, data)
        agent.config = data
        # Version bumps only on a config change - a rename should not make
        # in-flight calls think their configuration went stale.
        agent.version += 1

    return await _with_readiness(session, agent)


@router.delete("/{agent_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_agent(agent_id: str, session: AsyncSession = Depends(get_session)) -> None:
    """409 for the user's personal assistant: their reminders and their number need it."""
    agent = await require_scoped(session, Agent, agent_id)
    assistant = select(UserProfile.user_id).where(UserProfile.personal_agent_id == agent_id)
    if (await session.execute(assistant.limit(1))).first():
        raise HTTPException(
            409,
            "This is your personal assistant. It answers when you call the Voxa number and makes your reminder calls, "
            "so it cannot be deleted. You can edit it, or deactivate it on its page.",
        )

    call_count = (
        await session.execute(select(func.count(Call.id)).where(Call.agent_id == agent_id))
    ).scalar_one()

    if call_count:
        # Hard-deleting would orphan call history, which is the one thing an
        # enterprise customer will definitely notice. Soft-delete instead.
        agent.is_active = False
        logger.info("agent %s has %d calls - deactivated instead of deleted", agent_id, call_count)
        return

    await session.delete(agent)


@router.post("/{agent_id}/duplicate", response_model=AgentOut, status_code=status.HTTP_201_CREATED)
async def duplicate_agent(
    agent_id: str, scope: Scope, session: AsyncSession = Depends(get_session)
) -> AgentOut:
    """Clone an agent - the usual way to build a variant for A/B testing."""
    source = await require_scoped(session, Agent, agent_id)

    config = dict(source.config)
    _check_tools(scope, config)
    config["name"] = f"{source.name} (copy)"

    clone = Agent(
        workspace_id=source.workspace_id,
        name=f"{source.name} (copy)",
        description=source.description,
        config=config,
    )
    session.add(clone)
    await session.flush()
    return await _with_readiness(session, clone)


@router.post("/preview-prompt")
async def preview_prompt(config: AgentConfig) -> dict[str, object]:
    """Render the exact system prompt this config produces.

    Operators tune persona, role and style as separate fields; showing them the
    assembled result removes the guesswork about what the model actually sees.
    """
    prompt = build_system_prompt(config)
    unresolved = sorted(
        set(missing_variables(config.system_prompt, config.variables))
        | set(missing_variables(config.goal, config.variables))
        | set(missing_variables(config.conversation_instructions, config.variables))
        | set(missing_variables(config.first_message, config.variables))
    )

    return {
        "prompt": prompt,
        "characters": len(prompt),
        "estimated_tokens": len(prompt) // 4,
        # Substituted, because this is the greeting the caller actually hears -
        # the engine renders it through build_first_message too. Showing the
        # raw field here defeated the point of a preview: a template-built
        # agent displayed "Good day, {{business_name}}" and looked broken.
        "first_message": build_first_message(config),
        "effective_max_tokens": config.effective_max_tokens,
        #: Placeholders with no value - these will appear literally on the call.
        "unresolved_variables": unresolved,
    }
