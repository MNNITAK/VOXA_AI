"""A quality check takes an agent's id in its body (§15.3 B2)."""

from __future__ import annotations

from tests.isolation.registry import API, CANARY, create_agent


async def test_another_users_agent_cannot_be_checked(a, b):
    theirs = await create_agent(a)
    url = f"{API}/builder/quality-checks"
    answer = await b.post(url, json={"agent_id": theirs})
    unknown = await b.post(url, json={"agent_id": "no-such-agent"})
    assert answer.status_code == unknown.status_code == 404
    assert CANARY not in answer.text
    assert (await b.get(url, params={"agent_id": theirs})).json() == []
    # One's refused and running checks are not the other's.
    assert (await a.post(url, json={"agent_id": theirs})).status_code == 202
    assert (await b.post(url, json={"agent_id": await create_agent(b)})).status_code == 202
