"""B2: quality checks."""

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

B = f"{API}/builder"


async def create_quality_check(client: AsyncClient) -> str:
    from control_plane.db.models import SimResult, SimRun

    run = await _insert(
        client, SimRun(agent_id=await create_agent(client), agent_version=1, total=2, error=CANARY)
    )
    await _insert(
        client,
        SimResult(
            run_id=run, seq=0, persona="hesitant", verdict="failed",
            transcript=[{"role": "user", "text": CANARY}],
        ),
    )
    return run


plan(
    "quality_check",
    Resource(
        factory=create_quality_check,
        routes=(("GET", f"{B}/quality-checks/{{id}}"), ("POST", f"{B}/quality-checks/{{id}}/cancel")),
        listings=(f"{B}/quality-checks",),
        path_params=("check_id",),
    ),
)
plan_without_id(("GET", f"{B}/templates"), ("GET", f"{B}/personas"), why="constants")
plan_without_id(("POST", f"{B}/draft"), why="works on its own body")
plan_without_id(("POST", f"{B}/quality-checks"), why="tested in test_references.py")
