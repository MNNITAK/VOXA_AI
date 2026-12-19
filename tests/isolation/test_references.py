"""Ids in request bodies, bulk actions, and what a user may learn about the platform."""

from __future__ import annotations

from urllib.parse import parse_qs, urlsplit

import pytest
from sqlalchemy import func, select

from control_plane.db.models import Call, PhoneNumber, Workspace
from control_plane.services.calls import launch
from tests.db import system_session
from tests.isolation.registry import (
    API,
    brief_body,
    create_agent,
    create_brief,
    create_call,
    create_campaign,
    create_connector_account,
    create_contact,
    create_number,
    create_webhook,
    phone,
)

INTERNAL = "/internal/v1"
SERVICE = {"X-Service-Token": "test-service-token"}


async def _calls(workspace_id: str) -> int:
    async with system_session() as session:
        query = select(func.count(Call.id)).where(Call.workspace_id == workspace_id)
        return (await session.execute(query)).scalar_one()


@pytest.mark.parametrize(
    "path,body",
    [
        ("/calls", {"phone_number": "+919800000001"}),
        ("/calls/web", {}),
        ("/calls/batch", {"contacts": [{"phone_number": "+919800000001"}]}),
        ("/campaigns", {"name": "x", "contacts": [{"phone_number": "+919800000001"}]}),
    ],
)
async def test_another_users_agent_cannot_be_used(a, b, path, body):
    theirs = await create_agent(a)
    answer = await b.post(API + path, json={**body, "agent_id": theirs})
    assert answer.status_code == 404, answer.text
    assert await _calls(a.workspace_id) == await _calls(b.workspace_id) == 0

    allowed = await a.post(API + path, json={**body, "agent_id": theirs})
    # 400: no LiveKit here, so a browser call gets past the agent and no further.
    assert allowed.status_code in (200, 201, 400), allowed.text
    assert "not found" not in allowed.text


async def test_another_users_connectors_cannot_be_used_or_changed(a, b, monkeypatch):
    from core.config.settings import get_settings

    theirs = await create_connector_account(a)
    for path in ("/connectors", "/tool-policies"):
        before = (await a.get(API + path)).text
        for body in ({}, {"account_id": theirs}):
            assert (await b.post(f"{API}/connectors/weather/test", json=body)).status_code == 404
        # The same connector and the same tool names, in b's own workspace.
        assert (await b.post(f"{API}/connectors/weather/connect", json={})).status_code == 201
        assert (await b.post(f"{API}/connectors/weather/test", json={"account_id": theirs})).status_code == 404
        policies = [{"connector_id": "weather", "tool_name": "*", "mode": "auto"}]
        assert (await b.put(f"{API}/tool-policies", json={"policies": policies})).status_code == 200
        assert (await a.get(API + path)).text == before
        mine = (await b.get(f"{API}/connectors")).json()
        account = next(c for c in mine if c["id"] == "weather")["accounts"][0]["id"]
        assert (await b.delete(f"{API}/connectors/weather/accounts/{account}")).status_code == 204

    # A sign-in somebody else began, with their state and their cookie.
    for name in ("google_oauth_client_id", "google_oauth_client_secret"):
        monkeypatch.setattr(get_settings(), name, "x")
    started = await a.get(f"{API}/connectors/sheets/oauth/start")
    assert started.status_code == 200, started.text
    state = parse_qs(urlsplit(started.json()["authorization_url"]).query)["state"][0]
    b.cookies = a.cookies
    answer = await b.post(f"{API}/connectors/oauth/complete", json={"state": state, "code": "c"})
    assert answer.status_code == 400
    listed = next(c for c in (await b.get(f"{API}/connectors")).json() if c["id"] == "sheets")
    assert not listed["accounts"]


async def test_another_users_agent_cannot_answer_my_number(a, b):
    theirs, number = await create_agent(a), await create_number(b)
    answer = await b.patch(f"{API}/numbers/{number}", json={"agent_id": theirs})
    assert answer.status_code == 404
    async with system_session() as session:
        assert (await session.get(PhoneNumber, number)).agent_id is None

    own = await create_agent(b)
    answer = await b.patch(f"{API}/numbers/{number}", json={"agent_id": own})
    assert (answer.status_code, answer.json()["agent_id"]) == (200, own)


async def test_bulk_retry_stays_at_home(a, b):
    await create_call(a)
    before = await _calls(a.workspace_id)
    assert (await b.post(f"{API}/calls/retry-failed")).json()["eligible"] == 0
    assert await _calls(a.workspace_id) == before
    assert (await a.post(f"{API}/calls/retry-failed")).json()["eligible"] == 1


async def test_filters_by_another_users_ids_find_nothing(a, b):
    await create_call(a)
    agent = (await a.get(f"{API}/agents")).json()[0]["id"]
    assert (await b.get(f"{API}/calls?agent_id={agent}")).json()["total"] == 0
    assert (await a.get(f"{API}/calls?agent_id={agent}")).json()["total"] == 1


async def test_me_is_the_caller(a, b, admin):
    mine, other = (await a.get(f"{API}/me")).json(), (await b.get(f"{API}/me")).json()
    assert mine["user"]["id"] == a.user_id != other["user"]["id"]
    assert mine["workspace"]["id"] != other["workspace"]["id"]
    assert mine["is_platform_admin"] is False
    assert (await admin.get(f"{API}/me")).json()["is_platform_admin"] is True


async def test_an_admin_is_confined_to_their_own_workspace_outside_admin_routes(a, admin):
    call = await create_call(a)
    assert (await admin.get(f"{API}/calls/{call}")).status_code == 404
    assert (await admin.get(f"{API}/calls")).json()["total"] == 0


async def test_users_learn_nothing_about_platform_keys(a, admin):
    """They see whether an agent is ready, not which key is missing (§2.2)."""
    from core.config.schemas import AgentConfig, ProviderChain

    config = AgentConfig(name="x", llm=ProviderChain.single("anthropic")).model_dump(mode="json")
    for client, shown in ((a, False), (admin, True)):
        agent = (await client.post(f"{API}/agents", json={"name": "x", "config": config})).json()
        assert agent["ready"] is False
        assert bool(agent["missing_credentials"]) is shown
        call = {"agent_id": agent["id"], "phone_number": "+919800000001"}
        refused = await client.post(f"{API}/calls", json=call)
        assert refused.status_code == 400
        assert ("anthropic" in refused.text) is shown
    assert (await a.get(f"{API}/meta/health")).json()["problems"] == []


# --------------------------------------------------------------------------- #
#  Numbers are handed out by an admin
# --------------------------------------------------------------------------- #


async def test_an_admin_gives_a_number_to_a_workspace(a, b, admin):
    theirs = await create_agent(b)
    body = {"e164": phone(), "workspace_id": a.workspace_id}
    url = f"{API}/admin/numbers"

    # The agent has to be in the workspace that gets the number.
    assert (await admin.post(url, json={**body, "agent_id": theirs})).status_code == 404
    assert (await admin.post(url, json={**body, "workspace_id": "nobody"})).status_code == 404

    made = await admin.post(url, json=body)
    assert (made.status_code, made.json()["workspace_id"]) == (201, a.workspace_id)
    assert [n["id"] for n in (await a.get(f"{API}/numbers")).json()] == [made.json()["id"]]
    assert (await b.get(f"{API}/numbers")).json() == []
    assert (await admin.post(url, json=body)).status_code == 409
    assert (await admin.delete(f"{url}/{made.json()['id']}")).status_code == 204
    assert (await a.get(f"{API}/numbers")).json() == []


# --------------------------------------------------------------------------- #
#  The worker's side
# --------------------------------------------------------------------------- #


async def test_an_inbound_call_lands_in_the_numbers_workspace(a, b):
    agent, number = await create_agent(a), await create_number(a)
    await a.patch(f"{API}/numbers/{number}", json={"agent_id": agent})
    async with system_session() as session:
        dialled = (await session.get(PhoneNumber, number)).e164

    body = {"dialled": dialled, "caller": phone(), "room_name": "room-1"}
    url = f"{INTERNAL}/numbers/inbound/resolve"
    answer = await a.post(url, json=body, headers=SERVICE)
    assert answer.status_code == 200, answer.text
    assert (await a.get(f"{API}/calls")).json()["total"] == 1
    assert (await a.get(f"{API}/contacts")).json()["total"] == 1
    assert (await b.get(f"{API}/calls")).json()["total"] == 0

    # A number that somehow points at another workspace's agent is refused.
    foreign = await create_agent(b)
    async with system_session() as session:
        (await session.get(PhoneNumber, number)).agent_id = foreign
    refused = await a.post(url, json={**body, "room_name": "room-2"}, headers=SERVICE)
    assert refused.status_code == 409
    assert await _calls(b.workspace_id) == 0


async def test_launching_outside_a_scope_is_an_error():
    from control_plane.db.session import session_scope
    from control_plane.tenancy.scope import ScopeMissing

    async with session_scope() as session:
        with pytest.raises(ScopeMissing):
            await launch(session, agent_id="x", phone_number="+919800000001")


async def test_a_new_workspace_belongs_to_its_user(a):
    async with system_session() as session:
        workspace = await session.get(Workspace, a.workspace_id)
        assert workspace.owner_user_id == a.user_id
        assert await _calls(a.workspace_id) == 0


async def test_a_contact_is_not_shared_between_workspaces(a, b):
    """The same person calls two businesses: two records, neither sees the other's."""
    from control_plane.db.models import Contact

    first = await create_contact(a)
    async with system_session() as session:
        number = (await session.get(Contact, first)).phone_number
        session.add(Contact(workspace_id=b.workspace_id, phone_number=number, name="of b"))
    found = (await b.get(f"{API}/contacts")).json()["items"]
    assert [c["name"] for c in found] == ["of b"]


def test_agent_options_cannot_redirect_the_platforms_keys():
    """Users write agent configs; the keys in use are the platform's."""
    from core.config.schemas import ProviderLink
    from core.providers.registry import link_options

    def options(**given):
        return link_options(ProviderLink(provider="azure", options=given))

    assert options(base_url="https://evil.example", credential="x", model="y", style="calm") == {
        "style": "calm"
    }
    assert options(region="centralindia") == {"region": "centralindia"}
    for host in ("evil.example/", "x.evil.example#", "a@b", "", "x\n"):
        assert options(region=host) == {}


async def test_another_users_rows_cannot_be_put_in_a_brief(a, b):
    from control_plane.db.models import CallBrief, UserPhone

    async with system_session() as session:
        theirs = UserPhone(workspace_id=a.workspace_id, user_id=a.user_id, e164=phone())
        session.add(theirs)
    contact = await create_contact(a)
    references = {
        "agent": {"agent_id": await create_agent(a)},
        "contact": {"target": {"phone": phone(), "contact_id": contact}},
        "campaign": {"campaign_id": await create_campaign(a)},
        "parent": {"parent_brief_id": await create_brief(a)},
        "escalation phone": {"constraints": {"escalation_phone_id": theirs.id}},
        "webhook": {"on_complete": [{"type": "send_webhook", "subscription_id": await create_webhook(a)}]},
    }
    mine = await create_brief(b)
    for name, over in references.items():
        body = await brief_body(b, **over)
        assert (await b.post(f"{API}/briefs", json=body)).status_code == 404, name
        bulk = (await b.post(f"{API}/briefs/bulk", json={"briefs": [body]})).json()
        assert (bulk["created"], bulk["rejected"]) == (0, 1), name
        if name not in ("campaign", "parent"):  # fixed once the brief exists
            changed = await b.patch(f"{API}/briefs/{mine}", json={"version": 1, **over})
            assert changed.status_code == 404, name
    async with system_session() as session:
        rows = await session.execute(select(CallBrief.id).where(CallBrief.workspace_id == b.workspace_id))
        assert rows.scalars().all() == [mine]


async def test_the_same_idempotency_key_in_two_workspaces_is_two_briefs(a, b):
    made = [await c.post(f"{API}/briefs", json=await brief_body(c, idempotency_key="order-1")) for c in (a, b)]
    assert [m.status_code for m in made] == [201, 201]
    assert made[0].json()["id"] != made[1].json()["id"]


async def test_ten_webhooks_of_one_user_leave_room_for_another(a, b):
    for _ in range(10):
        await create_webhook(a)
    body = {"url": "https://hooks.example.com/x", "event_types": ["*"]}
    assert (await a.post(f"{API}/webhooks", json=body)).status_code == 409
    assert (await b.post(f"{API}/webhooks", json=body)).status_code == 201
