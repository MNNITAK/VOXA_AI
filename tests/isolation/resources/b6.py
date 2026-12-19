"""B6: lists of intent calls. Their ids are campaign ids, their entries are briefs."""

from __future__ import annotations

import uuid

from httpx import AsyncClient

from tests.isolation.registry import (
    API,
    CANARY,
    Resource,
    create_agent,
    phone,
    register,
)

B = f"{API}/intent-batches"
ENTRY = {"phone": "+919123456789", "objective": "taken over"}


async def create_batch(client: AsyncClient) -> str:
    made = await client.post(
        B,
        json={
            "name": CANARY, "agent_id": await create_agent(client), "idempotency_key": uuid.uuid4().hex,
            "entries": [{"phone": phone(), "name": CANARY, "objective": CANARY, "details": CANARY}],
        },
    )
    assert made.status_code == 201, made.text
    return made.json()["batch"]["id"]


register(
    "intent_batch",
    Resource(
        factory=create_batch,
        routes=(
            ("GET", f"{B}/{{id}}"),
            ("POST", f"{B}/{{id}}/entries"),
            ("POST", f"{B}/{{id}}/start"),
            ("POST", f"{B}/{{id}}/cancel"),
            ("POST", f"{B}/{{id}}/rerun-failed"),
        ),
        listings=(B,),
        path_params=("batch_id",),
        bodies={
            ("POST", f"{B}/{{id}}/entries"): {"entries": [ENTRY]},
        },
    ),
)


async def create_entry(client: AsyncClient) -> str:
    batch = await create_batch(client)
    return (await client.get(f"{B}/{batch}")).json()["entries"][0]["id"]


register(
    "intent_entry",
    Resource(
        factory=create_entry,
        routes=(("GET", f"{B}/entries/{{id}}"), ("PUT", f"{B}/entries/{{id}}")),
        path_params=("brief_id",),
        bodies={("PUT", f"{B}/entries/{{id}}"): {"version": 1, "entry": ENTRY}},
    ),
)
