"""In a browser call, who counts as the assistant's own user (§7.3 step 1)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from sqlalchemy import update

from control_plane.crypto import hash_api_key
from control_plane.db.models import Call, UserProfile, Workspace
from control_plane.services.telephony import telephony
from tests.db import system_session
from tests.isolation.registry import API, create_agent

SERVICE = {"X-Service-Token": "test-service-token"}


@pytest.fixture(autouse=True)
def _rooms(monkeypatch):
    async def room(call_id):
        return SimpleNamespace(room_name=f"call-{call_id[:12]}")

    async def token(*_):
        return "join"

    monkeypatch.setattr(telephony, "create_web_room", room)
    monkeypatch.setattr(telephony, "access_token", token)


async def _assistant(client) -> str:
    return (await client.get(f"{API}/me")).json()["personal_agent_id"]


async def _caller(client, agent_id, *, headers=None, **body) -> tuple[str, str | None]:
    answer = await client.post(f"{API}/calls/web", json={"agent_id": agent_id, **body}, headers=headers)
    assert answer.status_code == 201, answer.text
    async with system_session() as session:
        call = await session.get(Call, answer.json()["call_id"])
        return call.principal, call.principal_user_id


async def test_a_signed_in_user_is_known_to_their_own_assistant(a):
    assert await _caller(a, await _assistant(a)) == ("user", a.user_id)


async def test_nobody_is_known_to_a_business_agent(a):
    assert await _caller(a, await create_agent(a)) == ("unknown", None)


async def test_the_request_body_cannot_say_who_is_calling(a, b):
    claim = {"principal": "user", "principal_user_id": b.user_id, "signed_in_user_id": b.user_id}
    agent = await create_agent(a)
    assert await _caller(a, agent, metadata=claim, variables=claim, **claim) == ("unknown", None)
    assert await _caller(a, await _assistant(a), metadata=claim, **claim) == ("user", a.user_id)


async def test_another_users_assistant_cannot_be_called(a, b):
    answer = await b.post(f"{API}/calls/web", json={"agent_id": await _assistant(a)})
    assert answer.status_code == 404


async def test_a_workspace_key_is_not_a_person(a, client_without_session):
    async with system_session() as session:
        (await session.get(Workspace, a.workspace_id)).api_key_hash = hash_api_key("shared-key-of-a")
    key = {"X-API-Key": "shared-key-of-a"}
    assert await _caller(client_without_session, await _assistant(a), headers=key) == ("unknown", None)


async def test_a_service_token_or_no_session_starts_no_call(a, client_without_session):
    body = {"agent_id": await _assistant(a)}
    for headers in (SERVICE, {}):
        answer = await client_without_session.post(f"{API}/calls/web", json=body, headers=headers)
        assert answer.status_code == 401


async def test_a_profile_that_is_not_the_callers_does_not_count(a, b):
    """Only the assistant this user's profile names, in their own workspace."""
    other = await create_agent(a)
    async with system_session() as session:
        await session.execute(
            update(UserProfile).where(UserProfile.user_id == a.user_id).values(personal_agent_id=other)
        )
    former = (await a.get(f"{API}/agents")).json()
    former = next(x["id"] for x in former if x["id"] != other)
    assert await _caller(a, former) == ("unknown", None)


@pytest.fixture
async def client_without_session(sign_in):
    client = await sign_in()
    del client.headers["Authorization"]
    return client


async def test_only_the_owner_is_offered_the_assistants_own_tools(a, monkeypatch):
    async def dispatched(**_):
        return None

    monkeypatch.setattr(telephony, "dispatch_agent", dispatched)

    async def offered(agent_id) -> set[str]:
        answer = await a.post(f"{API}/calls/web", json={"agent_id": agent_id})
        connected = await a.post(f"{API}/calls/web/{answer.json()['call_id']}/connect")
        assert connected.status_code == 200, connected.text
        async with system_session() as session:
            call = await session.get(Call, answer.json()["call_id"])
            call.status, call.final_source = "completed", "reconciled"  # frees the line
            return {t["name"] for t in call.call_metadata["plan"]["agent_config"]["tools"]}

    own = {"note.add", "note.search", "task.add", "task.list", "task.complete", "reminder.create", "reminder.cancel"}
    assert own <= await offered(await _assistant(a))
    assert not own & await offered(await create_agent(a))
