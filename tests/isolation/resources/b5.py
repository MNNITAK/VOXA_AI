"""B5: the owner's dashboard."""

from __future__ import annotations

from httpx import AsyncClient

from control_plane.connectors.adapters.voxa_business import TITLE
from tests.isolation.registry import API, CANARY, Resource, _insert, create_call, plan, plan_without_id
from tests.isolation.resources.b3 import create_lead

B = f"{API}/business"


async def create_callback(client: AsyncClient) -> str:
    """With a lead, so that every part of the home page has something to leak."""
    from control_plane.db.models import Task

    await create_lead(client)
    return await _insert(
        client,
        Task(user_id=getattr(client, "user_id", "owner"), title=f"{TITLE}{CANARY}", call_id=await create_call(client)),
    )


plan(
    "business_callback",
    Resource(
        factory=create_callback,
        routes=(("POST", f"{B}/callbacks/{{id}}/done"),),
        listings=(f"{B}/home",),
        path_params=("task_id",),
    ),
)
plan_without_id(
    ("GET", f"{B}/analytics"), ("GET", f"{B}/digest"), ("PUT", f"{B}/digest"),
    why="figures and a setting of the caller's own workspace; tested in test_business.py",
)
