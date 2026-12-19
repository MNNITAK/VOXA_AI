"""B3: leads."""

from __future__ import annotations

from httpx import AsyncClient

from tests.isolation.registry import (
    API,
    CANARY,
    Resource,
    _insert,
    create_contact,
    plan,
    plan_without_id,
)

L = f"{API}/leads"


async def create_lead(client: AsyncClient) -> str:
    from control_plane.db.models import Lead, LeadScoreHistory

    lead = await _insert(
        client,
        Lead(
            contact_id=await create_contact(client), score=80, temperature="hot", why=CANARY,
            next_action=CANARY, notes=CANARY, interactions=1,
        ),
    )
    await _insert(client, LeadScoreHistory(lead_id=lead, score=80, temperature="hot", why=CANARY))
    return lead


plan(
    "lead",
    Resource(
        factory=create_lead,
        routes=(
            ("GET", f"{L}/{{id}}"),
            ("PATCH", f"{L}/{{id}}"),
            ("POST", f"{L}/{{id}}/mark-lost"),
            ("GET", f"{L}/{{id}}/scores"),
            ("GET", f"{L}/{{id}}/timeline"),
        ),
        listings=(L, f"{L}?temperature=hot", f"{L}/export"),
        path_params=("lead_id",),
        bodies={
            ("PATCH", f"{L}/{{id}}"): {"notes": "taken over"},
            ("POST", f"{L}/{{id}}/mark-lost"): {"reason": "taken over"},
        },
    ),
)
plan_without_id(
    ("GET", f"{L}/policy"), ("PUT", f"{L}/policy"), ("POST", f"{L}/import"),
    why="the caller's own workspace, whatever is sent",
)
