"""B1: knowledge and fact sheets."""

from __future__ import annotations

from httpx import AsyncClient

from tests.isolation.registry import (
    API,
    CANARY,
    Resource,
    _insert,
    create_agent,
    plan,
    plan_without_id,
)

K = f"{API}/knowledge"


async def create_source(client: AsyncClient) -> str:
    from control_plane.db.models import KnowledgeChunk, KnowledgeSource

    source = await _insert(client, KnowledgeSource(kind="faq", title=CANARY, status="ready", chunk_count=1))
    await _insert(client, KnowledgeChunk(source_id=source, seq=0, question=CANARY, text=CANARY))
    return source


async def create_fact_sheet(client: AsyncClient) -> str:
    """The id is the agent's."""
    from control_plane.db.models import AgentFactSheet

    agent = await create_agent(client)
    await _insert(client, AgentFactSheet(agent_id=agent, draft=CANARY))
    return agent


plan(
    "knowledge_source",
    Resource(
        factory=create_source,
        routes=(
            ("GET", f"{K}/sources/{{id}}"),
            ("POST", f"{K}/sources/{{id}}/refresh"),
            ("DELETE", f"{K}/sources/{{id}}"),
        ),
        listings=(f"{K}/sources",),
        path_params=("source_id",),
    ),
)
plan(
    "fact_sheet",
    Resource(
        factory=create_fact_sheet,
        routes=(
            ("GET", f"{K}/fact-sheets/{{id}}"),
            ("PUT", f"{K}/fact-sheets/{{id}}"),
            ("POST", f"{K}/fact-sheets/{{id}}/draft"),
        ),
        path_params=("agent_id",),
        bodies={("PUT", f"{K}/fact-sheets/{{id}}"): {"draft": "taken over"}},
    ),
)
# Each takes an ``agent_id``: add a test with another user's. A search must not find their text.
plan_without_id(
    *(("POST", f"{K}/sources/{kind}") for kind in ("file", "url", "faq", "sample")), ("POST", f"{K}/search"),
    why="tested in test_knowledge.py",
)
