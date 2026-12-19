"""Which daily budget the builder's model calls come from (§6.7)."""

from __future__ import annotations

from sqlalchemy import select

from control_plane.db.models import Workspace
from control_plane.db.session import session_scope
from control_plane.tenancy.scope import require_tenant_scope
from core.config.enums import TrustLevel, UsagePool


async def pool() -> UsagePool:
    """As for calls: by how far the workspace is trusted."""
    async with session_scope() as session:
        trust = await session.execute(
            select(Workspace.trust_level).where(Workspace.id == require_tenant_scope().workspace_id)
        )
    return UsagePool.APPROVED if trust.scalar_one_or_none() == TrustLevel.APPROVED else UsagePool.SANDBOX
