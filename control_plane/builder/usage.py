"""The builder's requests to the model: which daily budget pays, and what an unfinished one costs (§6.7)."""

from __future__ import annotations

import asyncio
from typing import Any

from sqlalchemy import select

from control_plane.db.models import Workspace
from control_plane.db.session import session_scope
from control_plane.metering import llm
from control_plane.metering.ledger import upsert_usage
from control_plane.tenancy.scope import require_tenant_scope
from core.config.enums import TrustLevel, UsageCategory, UsagePool, UsageSourceKind
from core.utils.clock import system_clock


async def pool() -> UsagePool:
    """As for calls: by how far the workspace is trusted."""
    async with session_scope() as session:
        trust = await session.execute(
            select(Workspace.trust_level).where(Workspace.id == require_tenant_scope().workspace_id)
        )
    return UsagePool.APPROVED if trust.scalar_one_or_none() == TrustLevel.APPROVED else UsagePool.SANDBOX


class CutOff(Exception):
    """We stopped waiting for the answer. The provider may charge for it, so it is in the ledger."""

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
    """``client.generate`` with a deadline. A missed one is charged as estimated from the request."""
    request_id = client.new_request_id()
    try:
        async with asyncio.timeout(timeout_s):
            return await client.generate(
                messages, max_tokens=max_tokens, tools=tools, request_id=request_id, **options
            )
    except TimeoutError:
        cost = client.estimate(messages, max_tokens=max_tokens, tools=tools)
        async with session_scope() as session:
            await upsert_usage(
                session,
                workspace_id=client.charged_workspace_id,
                at=system_clock.now(),
                source_kind=UsageSourceKind.LLM,
                source_id=request_id,
                category=UsageCategory.USD,
                pool=client.pool,
                amount=round(cost, 6),
            )
        raise CutOff(cost) from None
