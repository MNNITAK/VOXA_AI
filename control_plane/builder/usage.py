"""The builder's requests to the model: which daily budget pays, and what an unfinished one costs (§6.7)."""

from __future__ import annotations

import asyncio
from typing import Any

from sqlalchemy import select

from control_plane.db.models import Workspace
from control_plane.db.session import session_scope
from control_plane.metering import llm
from control_plane.tenancy.scope import require_tenant_scope
from core.config.enums import TrustLevel, UsagePool


async def pool() -> UsagePool:
    """As for calls: by how far the workspace is trusted."""
    async with session_scope() as session:
        trust = await session.execute(
            select(Workspace.trust_level).where(Workspace.id == require_tenant_scope().workspace_id)
        )
    return UsagePool.APPROVED if trust.scalar_one_or_none() == TrustLevel.APPROVED else UsagePool.SANDBOX


class CutOff(Exception):
    """We stopped waiting for the answer. The provider may charge for it, so what was booked stays booked."""

    def __init__(self, cost_usd: float) -> None:
        super().__init__("the model took too long")
        self.cost_usd = cost_usd


async def ask(
    client: llm.MeteredLLM,
    messages: list[dict[str, Any]],
    *,
    timeout_s: float,
    max_tokens: int,
    tools: list[dict[str, Any]] | None = None,
    **options: Any,
) -> llm.LLMResult:
    """``client.generate`` with a deadline. A missed one costs what was estimated from the request."""
    try:
        async with asyncio.timeout(timeout_s):
            return await client.generate(
                messages, max_tokens=max_tokens, tools=tools, **options
            )
    except TimeoutError:
        raise CutOff(client.estimate(messages, max_tokens=max_tokens, tools=tools)) from None
