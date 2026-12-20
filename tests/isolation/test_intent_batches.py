"""Lists of intent calls between two users (B6)."""

from __future__ import annotations

import uuid

from tests.isolation.registry import create_agent, phone
from tests.isolation.resources.b6 import B


def body(agent_id: str, key: str, number: str) -> dict:
    return {
        "name": "List", "agent_id": agent_id, "idempotency_key": key,
        "entries": [{"phone": number, "objective": "Ask about the order."}],
    }


async def test_another_users_agent_cannot_call(a, b):
    theirs = await create_agent(a)
    foreign = await b.post(B, json=body(theirs, uuid.uuid4().hex, phone()))
    unknown_id = str(uuid.uuid4())
    unknown = await b.post(B, json=body(unknown_id, uuid.uuid4().hex, phone()))
    assert (foreign.status_code, unknown.status_code) == (404, 404)
    assert foreign.text.replace(theirs, "") == unknown.text.replace(unknown_id, "")
    assert (await b.get(B)).json()["total"] == 0


async def test_the_same_key_and_the_same_entry_are_new_for_somebody_else(a, b):
    key, number = uuid.uuid4().hex, phone()
    first = await a.post(B, json=body(await create_agent(a), key, number))
    second = await b.post(B, json=body(await create_agent(b), key, number))
    assert (first.status_code, second.status_code) == (201, 201)
    assert second.json()["items"][0]["status"] == "created"
    assert first.json()["batch"]["id"] != second.json()["batch"]["id"]
