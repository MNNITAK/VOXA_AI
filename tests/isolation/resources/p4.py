"""P4: overnight lists."""

from __future__ import annotations

from httpx import AsyncClient

from tests.isolation.registry import API, CANARY, Resource, _insert, plan, plan_without_id

P = f"{API}/personal/overnight"


async def create_list(client: AsyncClient) -> str:
    from control_plane.db.models import DeferredBatch

    return await _insert(client, DeferredBatch(user_id=client.user_id, status="draft", instructions=CANARY))


async def create_item(client: AsyncClient) -> str:
    from control_plane.db.models import DeferredTaskRun

    return await _insert(
        client,
        DeferredTaskRun(
            batch_id=await create_list(client), step_no=1, title=CANARY, status="needs_input", readback=CANARY,
            action={"tool": "email.send", "args": {"to": CANARY}, "reads": False},
        ),
    )


plan(
    "overnight_list",
    Resource(
        factory=create_list,
        routes=(("POST", f"{P}/{{id}}/start"), ("POST", f"{P}/{{id}}/stop")),
        listings=(P,),
        path_params=("list_id",),
        bodies={("POST", f"{P}/{{id}}/start"): {"allow": {}}},
    ),
)
plan(
    "overnight_item",
    Resource(
        factory=create_item,
        routes=(("POST", f"{P}/items/{{id}}/allow"), ("POST", f"{P}/items/{{id}}/dismiss")),
        listings=(P,),
        path_params=("item_id",),
        bodies={("POST", f"{P}/items/{{id}}/allow"): {"action_hash": "0" * 64}},
    ),
)
plan_without_id(("POST", P), why="the caller's own, whatever is sent")
