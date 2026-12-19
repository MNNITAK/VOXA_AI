"""The plan a worker fetches for a call that has no brief.

TEMPORARY(W0-3/F2): brief attempts get their plan from
``control_plane.briefs.compile.compile_call_plan``. Phone calls placed by the
legacy ``launch()``, browser calls and inbound calls have no brief, so their
:class:`~core.briefs.plan.CallPlan` is built here from the agent's config.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.connectors.compile import with_connector_tools
from control_plane.db.models import Call, Workspace
from control_plane.security.calltoken import mint_call_token
from core.briefs.plan import CallPlan
from core.config.schemas import AgentConfig, coerce_variables
from core.config.settings import get_settings


def without_plan(metadata: dict | None) -> dict:
    """``call_metadata`` as the operator supplied it, without the stored plan."""
    return {k: v for k, v in (metadata or {}).items() if k != "plan"}


async def attach_plan(session: AsyncSession, call: Call, config: AgentConfig) -> str:
    """Store the call's plan on its row and return a fresh call token.

    The caller must commit before handing the token to anyone: the worker
    looks the call up from another connection.
    """
    workspace = await session.get(Workspace, call.workspace_id)
    metadata = without_plan(call.call_metadata)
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
