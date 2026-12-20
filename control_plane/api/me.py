"""The signed-in user and their workspace."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import Scope
from control_plane.db.models import User, UserProfile, Workspace
from control_plane.db.session import get_session
from core.config.settings import get_settings

router = APIRouter(prefix="/me", tags=["me"])


@router.get("")
async def me(scope: Scope, session: AsyncSession = Depends(get_session)) -> dict[str, Any]:
    """Who is signed in. ``user`` is null for local development and API keys."""
    # The guard confines all three to the caller's own rows.
    user = (await session.execute(select(User))).scalar_one_or_none()
    workspace = (await session.execute(select(Workspace))).scalar_one_or_none()
    profile = (await session.execute(select(UserProfile))).scalar_one_or_none()
    settings = get_settings()
    return {
        "user": {"id": user.id, "email": user.email, "name": user.name} if user else None,
        "is_platform_admin": scope.is_platform_admin,
        "workspace": {
            "id": scope.workspace_id,
            "name": workspace.name if workspace else "Local development",
            "trust_level": workspace.trust_level if workspace else None,
            "timezone": workspace.timezone if workspace else None,
        },
        "personal_agent_id": profile.personal_agent_id if profile else None,
        #: For the "+91 numbers only in this beta" notice.
        "allowed_dial_prefixes": [
            p.strip() for p in settings.allowed_dial_prefixes.split(",") if p.strip()
        ],
    }
