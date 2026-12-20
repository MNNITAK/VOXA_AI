"""Anyone may call this agent: an admin's own agent on the shared number, for a while (ARCHITECTURE §10)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import AdminScope
from control_plane.db.models import Agent, UserProfile, Workspace
from control_plane.db.session import get_session
from control_plane.services import open_line
from control_plane.services.credentials import agent_readiness
from control_plane.tenancy import with_scope
from control_plane.tenancy.queries import require_scoped
from core.config.enums import TrustLevel
from core.config.settings import get_settings
from core.utils.clock import system_clock

logger = logging.getLogger(__name__)

#: Mounted under ``/admin``.
router = APIRouter(prefix="/open-line", tags=["admin"])
Db = Annotated[AsyncSession, Depends(get_session)]


class OpenLineIn(open_line.Limits):
    agent_id: str = Field(max_length=36)
    #: It ends by itself after this long.
    hours: int = Field(default=24, ge=1, le=168)


class OpenLineOut(BaseModel):
    """``agent_id``, ``until`` and ``limits`` are null while nobody but users is answered."""

    agent_id: str | None
    until: datetime | None
    limits: open_line.Limits | None
    today: open_line.Usage
    #: The number to call.
    number: str | None


async def _out(session: AsyncSession, workspace_id: str) -> OpenLineOut:
    now = system_clock.now()
    line = await open_line.current(session, now)
    if line is not None and line.workspace_id != workspace_id:
        # Another admin's: which agent it is, is theirs to know.
        raise HTTPException(409, f"Another admin's agent takes calls from anyone until {line.until:%d %b %H:%M} UTC.")
    with with_scope(workspace_id):
        today = await open_line.usage(session, now)
    limits = open_line.Limits(**line.model_dump(include=set(open_line.Limits.model_fields))) if line else None
    return OpenLineOut(
        agent_id=line and line.agent_id, until=line and line.until, limits=limits, today=today,
        number=get_settings().shared_did,
    )


def _workspace(admin: AdminScope) -> str:
    if not admin.workspace_id:
        raise HTTPException(400, "Sign in with your own account: the agent has to be yours.")
    return admin.workspace_id


Mine = Annotated[str, Depends(_workspace)]


@router.get("", response_model=OpenLineOut)
async def get_open_line(workspace_id: Mine, session: Db) -> Any:
    return await _out(session, workspace_id)


@router.put("", response_model=OpenLineOut)
async def open_the_line(payload: OpenLineIn, workspace_id: Mine, session: Db) -> Any:
    """Callers we do not know reach this agent, as ordinary calls to a business."""
    await _out(session, workspace_id)  # refuses while another admin's is open
    now = system_clock.now()
    with with_scope(workspace_id):
        agent = await require_scoped(session, Agent, payload.agent_id)
        assistant = select(UserProfile.user_id).where(UserProfile.personal_agent_id == agent.id)
        if (await session.execute(assistant)).first():
            raise HTTPException(409, "This is a personal assistant. Only a business agent can take these calls.")
        if not agent.is_active or not (await agent_readiness(session, agent.config))["ready"]:
            raise HTTPException(409, "This agent is switched off or not ready to take calls yet.")
        trust = (await session.execute(select(Workspace.trust_level))).scalar_one_or_none()
        if trust != TrustLevel.APPROVED:
            raise HTTPException(409, "Your workspace has to be approved first.")
    line = open_line.OpenLine(
        **payload.model_dump(exclude={"hours"}), workspace_id=workspace_id, until=now + timedelta(hours=payload.hours)
    )
    await open_line.start(session, line, now=now)
    logger.warning("open line: anybody may call agent %s until %s", agent.id, line.until)
    return await _out(session, workspace_id)


@router.delete("", response_model=OpenLineOut)
async def close_the_line(workspace_id: Mine, session: Db) -> Any:
    """Whoever opened it. Calls in progress end by themselves, after five minutes at most."""
    await open_line.stop(session, now=system_clock.now())
    return await _out(session, workspace_id)
