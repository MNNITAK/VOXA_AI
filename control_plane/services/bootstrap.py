"""What a new workspace contains before its owner does anything (ARCHITECTURE §2.2).

Minimal on purpose: a profile, the default tool policies and an unconfigured
personal assistant. Demo content is the ``bootstrap:{ws}`` job's (P1, B1).
"""

from __future__ import annotations

import functools
import uuid
from typing import Any
from zoneinfo import available_timezones

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import Agent, ToolPolicy, User, UserProfile, Workspace
from control_plane.tenancy.scope import with_scope
from core.config.enums import AgentRole
from core.config.schemas import AgentConfig

#: ``workspaces.settings`` key recording that a workspace was bootstrapped.
#: Absent on workspaces that predate this module (``default``), which are
#: filled in at their owner's next sign-in.
MARKER = "bootstrap"
VERSION = 1

#: Platform-wide defaults per risk tier (§7.3), stored as the connector ``*``.
#: A row naming a connector or tool overrides them.
DEFAULT_POLICIES: dict[str, str] = {
    "read": "auto",
    "draft": "auto",
    "write": "confirm",
    "external_send": "confirm",
    "money": "confirm",
}

ASSISTANT_NAME = "Personal assistant"


def assistant_config() -> dict[str, Any]:
    return AgentConfig(
        name=ASSISTANT_NAME,
        role=AgentRole.RECEPTIONIST,
        goal="Help the person who owns this account with whatever they ask.",
    ).model_dump(mode="json")


_timezones = functools.cache(available_timezones)  # walks the tz database on disk


def valid_timezone(raw: str | None) -> str | None:
    """The zone name if it is a real one. It comes from a browser header."""
    name = (raw or "").strip()
    return name if name in _timezones() else None


async def ensure_bootstrap(
    session: AsyncSession, workspace: Workspace, user: User, *, timezone: str | None = None
) -> bool:
    """Give ``workspace`` its starting rows. True when something was written.

    Idempotent, and safe when several first requests arrive together: they
    queue on the workspace row, and the marker commits with the rows.
    """
    workspace_id, user_id = workspace.id, user.id
    done = (workspace.settings or {}).get(MARKER) == VERSION
    if done and (workspace.timezone or not timezone):
        return False

    with with_scope(workspace_id, user_id=user_id):
        locked = (
            await session.execute(
                select(Workspace)
                .where(Workspace.id == workspace_id)
                .with_for_update()
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        if not locked.timezone and timezone:
            locked.timezone = timezone
            await session.execute(
                update(UserProfile).where(UserProfile.timezone.is_(None)).values(timezone=timezone)
            )

        if (locked.settings or {}).get(MARKER) != VERSION:
            profile = (
                await session.execute(select(UserProfile).where(UserProfile.user_id == user_id))
            ).scalar_one_or_none()
            if profile is None:
                assistant = Agent(
                    id=str(uuid.uuid4()),
                    name=ASSISTANT_NAME,
                    description="Answers you, once you have set it up.",
                    config=assistant_config(),
                )
                session.add(assistant)
                await session.flush()
                session.add(
                    UserProfile(
                        user_id=user_id,
                        display_name=user.name or None,
                        timezone=locked.timezone,
                        notify_email=user.email or None,
                        personal_agent_id=assistant.id,
                    )
                )
            await session.execute(
                insert(ToolPolicy)
                .values(
                    [
                        {
                            "id": str(uuid.uuid4()),
                            "workspace_id": workspace_id,
                            "connector_id": "*",
                            "tool_name": f"tier:{tier}",
                            "tier": tier,
                            "mode": mode,
                        }
                        for tier, mode in DEFAULT_POLICIES.items()
                    ]
                )
                .on_conflict_do_nothing(constraint="uq_tool_policy")
            )
            locked.settings = {**(locked.settings or {}), MARKER: VERSION}
        await session.flush()
    return True


async def untouched(session: AsyncSession, profile: UserProfile | None) -> bool:
    """Whether the current workspace's agents and policies are only what
    :func:`ensure_bootstrap` made. Used before deleting it (claim script)."""
    agents = (await session.execute(select(Agent))).scalars().all()
    policies = (await session.execute(select(func.count(ToolPolicy.id)))).scalar_one()
    own = profile.personal_agent_id if profile else None
    return (
        all(a.id == own and a.version == 1 and a.config == assistant_config() for a in agents)
        and policies <= len(DEFAULT_POLICIES)
    )
