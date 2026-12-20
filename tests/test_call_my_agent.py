"""Who answers the shared number when a user, or anybody, calls a business agent (ARCHITECTURE §10)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select, text, update

from control_plane.db.models import (
    Agent, Call, Contact, DncEntry, Lead, PlatformDnc, SystemFlag, User, UserProfile, Workspace,
)
from control_plane.briefs.wording import ANSWERING
from control_plane.leads import service as leads
from control_plane.metering import pools
from control_plane.services import open_line, routing
from control_plane.tenancy import with_scope
from control_plane.db.session import session_scope
from core.config.enums import UsagePool
from core.config.schemas import AgentConfig, ProviderChain
from core.config.settings import get_settings
from tests.compliance_world import clean_slate, roomy
from tests.connector_kit import API, INTERNAL, SERVICE, add_account, http_client, new_person, signed_in
from tests.db import system_session
from tests.gate import providers_ready
from tests.test_inbound_routing import PIN, SECRET, add, booked, call_of, count, did, end, enter, local, ring, tools, user_with

CLINIC = "You answer for the clinic."


@pytest.fixture(autouse=True)
async def _ready(monkeypatch):
    await clean_slate()
    await providers_ready()
    roomy(monkeypatch)
    monkeypatch.setattr(get_settings(), "sandbox_daily_usd", 5.0)
    monkeypatch.setattr(get_settings(), "pool_sandbox_usd", 50.0)


@pytest.fixture
async def client():
    async with http_client() as http:
        yield http


async def business_agent(person, **over) -> str:
    config = AgentConfig(name="Clinic desk", goal=CLINIC, first_message="How can I help?", **over).model_dump(mode="json")
    (agent_id,) = await add(Agent(workspace_id=person.workspace_id, name="Clinic desk", config=config))
    return agent_id


async def owner(**over) -> tuple:
    """A user with an assistant, a verified phone, and a business agent that answers them."""
    phone = local()
    person, assistant = await user_with(f"+91{phone}", **over)
    agent_id = await business_agent(person)
    await choose(person, agent_id)
    return person, phone, agent_id, assistant


async def choose(person, agent_id: str | None) -> None:
    async with system_session() as session:
        await session.execute(
            update(UserProfile).where(UserProfile.user_id == person.user_id).values(inbound_agent_id=agent_id)
        )


async def change(agent_id: str, **values) -> None:
    async with system_session() as session:
        await session.execute(update(Agent).where(Agent.id == agent_id).values(**values))


async def star(client, ringing: dict, *, status: int = 200) -> dict:
    headers = {**SERVICE, "X-Call-Token": ringing["call_token"]}
    answer = await client.post(f"{INTERNAL}/calls/{ringing['call_id']}/assistant", headers=headers)
    assert answer.status_code == status, answer.text
    return answer.json()


# -- my own agent -------------------------------------------------------------


async def test_my_agent_answers_me_like_a_customer(client):
    person, phone, agent_id, _ = await owner()
    await add_account(person, "weather")
    ringing = await ring(client, await did(), f"0{phone}")
    plan = ringing["plan"]
    assert plan["guards"] == {} and (plan["principal"], plan["user_id"]) == ("third_party", None)
    assert plan["agent_config"]["goal"] == CLINIC and plan["metadata"]["route"] == "demo"
    opening = plan["first_message"]
    assert opening.endswith("How can I help?") and "AI" in opening and plan["first_message_interruptible"] is False
    said = json.dumps(plan)
    for private in (SECRET, "chemotherapy", "Asha", "note.", "task.", "reminder.", "calendar.", "request_pin", "weather"):
        assert private not in said, private
    call = await call_of(ringing)
    assert (call.agent_id, call.principal, call.principal_user_id) == (agent_id, "third_party", None)
    assert {pool for pool, _ in (await booked(ringing)).values()} == {"self"}
    # Nothing they say opens their own data.
    headers = {**SERVICE, "X-Call-Token": ringing["call_token"]}
    for tool, arguments in (("note.search", {"query": "x"}), ("task.list", {}), ("reminder.create", {"text": "x", "when": "kal"})):
        body = {"call_id": ringing["call_id"], "tool": tool, "arguments": arguments}
        assert (await client.post(f"{INTERNAL}/tools/execute", headers=headers, json=body)).json()["status"] == "denied"
    pin = await client.post(f"{INTERNAL}/calls/{ringing['call_id']}/pin", headers=headers, json={"digits": PIN})
    assert pin.status_code == 403

    await end(client, ringing, 60)
    assert (await booked(ringing))["seconds"] == ("self", 60)


async def test_it_makes_a_demo_lead(client):
    person, phone, agent_id, _ = await owner()
    ringing = await ring(client, await did(), phone)
    await end(client, ringing, 30)
    with with_scope(person.workspace_id):
        async with session_scope() as session:
            await leads.record_call(session, await session.get(Call, ringing["call_id"]))
    async with system_session() as session:
        (lead,) = (await session.execute(select(Lead).where(Lead.workspace_id == person.workspace_id))).scalars()
        assert lead.is_demo
    with signed_in(person):
        shown = (await client.get(f"{API}/leads/{lead.id}")).json()
    assert ringing["call_id"] in json.dumps(shown)


async def test_without_a_choice_nothing_changes(client):
    phone = local()
    person, assistant = await user_with(f"+91{phone}")
    await business_agent(person)
    for chosen in (None, assistant):
        await choose(person, chosen)
        ringing = await ring(client, await did(), phone)
        assert ringing["plan"]["guards"] == {"pin_required": True} and (await call_of(ringing)).agent_id == assistant


@pytest.mark.parametrize("why", ["off", "deleted", "unready", "foreign", "no_budget"])
async def test_an_agent_that_cannot_answer_leaves_it_to_the_assistant(client, monkeypatch, why):
    person, phone, agent_id, assistant = await owner()
    if why == "off":
        await change(agent_id, is_active=False)
    elif why == "deleted":
        async with system_session() as session:
            await session.delete(await session.get(Agent, agent_id))
    elif why == "unready":
        config = AgentConfig(name="x", llm=ProviderChain.single("anthropic")).model_dump(mode="json")
        await change(agent_id, config=config)
    elif why == "foreign":
        stranger = await new_person()
        theirs = await business_agent(stranger)
        async with system_session() as session:  # not possible through the API
            await session.execute(
                text("UPDATE user_profile SET inbound_agent_id = :a WHERE user_id = :u").bindparams(a=theirs, u=person.user_id)
            )
    else:
        monkeypatch.setattr(get_settings(), "self_daily_usd", 0.0001)
    ringing = await ring(client, await did(), phone)
    assert ringing["plan"]["guards"] == {"pin_required": True} and (await call_of(ringing)).agent_id == assistant
    if why not in ("no_budget",):
        with signed_in(person):
            shown = (await client.get(f"{API}/personal/inbound")).json()
        assert shown["unavailable"] is True


async def test_calls_to_my_agent_leave_what_reminders_need(client, monkeypatch):
    """A caller ID can be forged, so others could make these calls too."""
    monkeypatch.setattr(get_settings(), "self_daily_minutes", 20)
    monkeypatch.setattr(get_settings(), "max_call_seconds", 300)
    person, phone, agent_id, assistant = await owner()
    number, reached = await did(), []
    for _ in range(4):
        ringing = await ring(client, number, phone)
        reached.append((await call_of(ringing)).agent_id)
        await end(client, ringing, 300)
    assert reached == [agent_id, agent_id, assistant, assistant]
    with with_scope(person.workspace_id):
        async with session_scope() as session:
            left = await pools.remaining(
                session, workspace_id=person.workspace_id, pool=UsagePool.SELF, at=datetime.now(UTC)
            )
    assert left.seconds == 600


@pytest.mark.parametrize("state", [{"verified": False}, {"cooling": True}])
async def test_an_unproven_phone_reaches_nobodys_agent(client, state):
    _, phone, _, _ = await owner(**state)
    await ring(client, await did(), phone, status=409)


# -- the star key -------------------------------------------------------------


async def test_star_brings_my_assistant_behind_the_pin(client):
    person, phone, agent_id, assistant = await owner(timezone="Asia/Dubai")
    voice = {"voice_id": "clinic-voice"}
    async with system_session() as session:
        row = await session.get(Agent, agent_id)
        row.config = {**row.config, "voice": {**row.config["voice"], **voice}}
    ringing = await ring(client, await did(), phone)
    plan = (await star(client, ringing))["plan"]
    assert plan["guards"] == {"pin_required": True} and plan["first_message"] is None and not plan["extra_context"]
    said = json.dumps(plan)
    assert SECRET not in said and "Asha" not in said and CLINIC not in said
    assert plan["agent_config"]["first_message"] in routing.PIN_GREETING.values()
    assert plan["max_duration_s"] <= routing.UNVERIFIED_S + 5 and tools(plan) == {"end_call", "request_pin", "opt_out"}
    assert (await star(client, ringing))["plan"] == plan, "the first answer may have been lost"
    call = await call_of(ringing)
    assert (call.agent_id, call.contact_id, call.principal_user_id) == (assistant, None, person.user_id)

    assert (await enter(client, ringing, "111222"))["ok"] is False
    opened = (await enter(client, ringing, PIN))["plan"]
    assert opened["agent_config"]["goal"] == SECRET and opened["timezone"] == "Asia/Dubai" and opened["guards"] == {}
    # The engine cannot change its voice during a call.
    assert opened["agent_config"]["voice"]["voice_id"] == "clinic-voice"
    assert opened["max_duration_s"] == 600
    await star(client, ringing, status=409)
    await end(client, ringing, 60)
    assert {pool for pool, _ in (await booked(ringing)).values()} == {"self"}


async def test_star_is_for_my_own_calls_and_counts_as_unverified(client):
    person, phone, _, _ = await owner()
    number = await did()
    for _ in range(routing.UNVERIFIED_PER_DAY):
        ringing = await ring(client, number, phone)
        await star(client, ringing)
        await end(client, ringing, 5)
    await star(client, await ring(client, number, phone), status=409)

    fixed = await did(shared=False, person=person, agent_id=await business_agent(person))
    await star(client, await ring(client, fixed, local()), status=409)


# -- the setting --------------------------------------------------------------


async def test_the_setting_takes_only_my_own_ready_business_agents(client, monkeypatch):
    phone = local()
    person, assistant = await user_with(f"+91{phone}")
    agent_id, other = await business_agent(person), await business_agent(await new_person())
    url = f"{API}/personal/inbound"
    monkeypatch.setattr(get_settings(), "shared_did", "+918000000001")
    with signed_in(person):
        before = (await client.get(url)).json()
        assert before == {
            "agent_id": None, "unavailable": False, "number": "+918000000001", "phone_verified": True, "has_pin": True,
        }
        chosen = await client.put(url, json={"agent_id": agent_id})
        assert chosen.status_code == 200 and chosen.json()["agent_id"] == agent_id
        assert (await client.put(url, json={"agent_id": other})).status_code == 404
        assert (await client.put(url, json={"agent_id": assistant})).status_code == 409
        await change(agent_id, is_active=False)
        assert (await client.put(url, json={"agent_id": agent_id})).status_code == 409
        assert (await client.put(url, json={})).status_code == 422
        assert (await client.put(url, json={"agent_id": None})).json()["agent_id"] is None


# -- anyone may call ------------------------------------------------------------


@pytest.fixture
async def admin():
    person = await new_person()
    async with system_session() as session:
        (await session.get(User, person.user_id)).is_platform_admin = True
        (await session.get(Workspace, person.workspace_id)).trust_level = "approved"
    return person


async def opened(person, agent_id: str, *, hours: float = 24, **limits) -> None:
    line = open_line.OpenLine(
        workspace_id=person.workspace_id, agent_id=agent_id, until=datetime.now(UTC) + timedelta(hours=hours), **limits
    )
    async with system_session() as session:
        await session.merge(SystemFlag(key=open_line.FLAG, value=line.model_dump(mode="json")))


async def test_strangers_reach_the_open_agent_as_customers(client, admin):
    agent_id, number, caller = await business_agent(admin), await did(), local()
    await ring(client, number, caller, status=409)
    await opened(admin, agent_id)
    ringing = await ring(client, number, caller)
    plan = ringing["plan"]
    assert (plan["workspace_id"], plan["principal"], plan["user_id"]) == (admin.workspace_id, "third_party", None)
    assert plan["metadata"]["route"] == "open" and plan["max_duration_s"] == open_line.CALL_S
    assert "AI" in plan["first_message"]
    assert {pool for pool, _ in (await booked(ringing)).values()} == {"approved"}
    assert await count(Contact, Contact.workspace_id == admin.workspace_id, Contact.phone_number == f"+91{caller}") == 1
    await star(client, ringing, status=409)
    await end(client, ringing, 60)
    with with_scope(admin.workspace_id):
        async with session_scope() as session:
            lead = await leads.record_call(session, await session.get(Call, ringing["call_id"]))
            assert lead is not None and not lead.is_demo
            used = await open_line.usage(session, datetime.now(UTC))
    assert (used.calls, used.minutes) == (1, 1) and used.usd > 0


async def test_users_and_people_who_opted_out_keep_their_route(client, admin):
    await opened(admin, await business_agent(admin))
    number, info = await did(), await did(policy="info_agent")
    phone = local()
    _, assistant = await user_with(f"+91{phone}")
    assert (await call_of(await ring(client, number, phone))).agent_id == assistant
    await change(assistant, is_active=False)
    await ring(client, number, phone, status=409)
    platform, mine, contact = local(), local(), local()
    await add(
        DncEntry(workspace_id=admin.workspace_id, phone=f"+91{mine}", source="manual"),
        Contact(workspace_id=admin.workspace_id, phone_number=f"+91{contact}", do_not_call=True),
    )
    async with system_session() as session:
        session.add(PlatformDnc(phone=f"+91{platform}", source="opt_out_confirmed"))
    for stopped in (platform, mine, contact):
        await ring(client, number, stopped, status=409)
        assert (await ring(client, info, stopped))["plan"]["metadata"]["route"] == "info"


@pytest.mark.parametrize("why", ["over", "off", "not_approved", "not_admin", "broken"])
async def test_it_closes_by_itself(client, admin, why):
    agent_id = await business_agent(admin)
    await opened(admin, agent_id, hours=-1 if why == "over" else 24)
    async with system_session() as session:
        if why == "not_approved":
            (await session.get(Workspace, admin.workspace_id)).trust_level = "sandbox"
        elif why == "not_admin":
            (await session.get(User, admin.user_id)).is_platform_admin = False
        elif why == "broken":
            (await session.get(SystemFlag, open_line.FLAG)).value = {"agent_id": agent_id}
    if why == "off":
        await change(agent_id, is_active=False)
    await ring(client, await did(), local(), status=409)
    assert (await ring(client, await did(policy="info_agent"), local()))["plan"]["metadata"]["route"] == "info"


@pytest.mark.parametrize("limits,calls,reason", [
    ({"calls_per_day": 2}, 2, "USER_CAP_CALLS"), ({"minutes_per_day": 6}, 2, "USER_CAP_MINUTES"),
    ({"usd_per_day": 0.2}, 1, "USER_CAP_USD"),
])
async def test_the_limits_of_a_day_hold(client, admin, monkeypatch, limits, calls, reason):
    monkeypatch.setattr(get_settings(), "call_cost_per_minute_usd", 0.03)
    await opened(admin, await business_agent(admin), **limits)
    number = await did()
    lengths = [(await ring(client, number, local()))["plan"]["max_duration_s"] for _ in range(calls)]
    assert sum(lengths) / 60 <= limits.get("minutes_per_day", 999)
    assert sum(lengths) / 60 * 0.03 <= limits.get("usd_per_day", 999) + 1e-6
    if reason == "USER_CAP_USD":
        await ring(client, number, local())  # the rest of the money, for 100 seconds
    refused = await ring(client, number, local(), status=409)
    assert reason in refused["detail"], refused


async def test_one_caller_gets_only_their_share(client, admin):
    await opened(admin, await business_agent(admin), calls_per_caller=2)
    number = await did()
    for caller in (local(), None):
        for _ in range(2):
            await ring(client, number, caller)
        assert "CALLER_CAP_CALLS" in (await ring(client, number, caller or "anonymous", status=409))["detail"]


async def test_only_an_admin_opens_it_and_only_for_their_own_agent(client, admin, monkeypatch):
    from control_plane.api import deps
    from control_plane.main import app

    url = f"{API}/admin/open-line"
    agent_id, other = await business_agent(admin), await business_agent(await new_person())
    plain = await new_person()
    with signed_in(plain):
        assert (await client.put(url, json={"agent_id": other})).status_code == 403

    def scope(person):
        return lambda: deps.TenantScope(person.workspace_id, "identity", person.user_id, True)

    monkeypatch.setitem(app.dependency_overrides, deps.identify, scope(admin))
    closed = (await client.get(url)).json()
    assert (closed["agent_id"], closed["limits"], closed["today"]["calls"]) == (None, None, 0)
    assert (await client.put(url, json={"agent_id": other})).status_code == 404
    for bad in ({"hours": 0}, {"hours": 1000}, {"usd_per_day": 500}, {"calls_per_day": 10_000}):
        assert (await client.put(url, json={"agent_id": agent_id, **bad})).status_code == 422
    shown = (await client.put(url, json={"agent_id": agent_id, "usd_per_day": 1})).json()
    assert shown["agent_id"] == agent_id and shown["limits"]["usd_per_day"] == 1
    left = datetime.fromisoformat(shown["until"]) - datetime.now(UTC)
    assert timedelta(hours=23, minutes=59) < left <= timedelta(hours=24)
    await ring(client, await did(), local())

    second = await new_person()
    async with system_session() as session:
        (await session.get(User, second.user_id)).is_platform_admin = True
    monkeypatch.setitem(app.dependency_overrides, deps.identify, scope(second))
    hidden = await client.get(url)
    assert hidden.status_code == 409 and agent_id not in hidden.text
    assert (await client.delete(url)).json()["agent_id"] is None
    mine = await business_agent(second)
    assert (await client.put(url, json={"agent_id": mine})).status_code == 409, "not approved"
    await ring(client, await did(), local(), status=409)


def test_every_indian_voice_says_that_an_ai_answers():
    from core.providers.tts.sarvam import _TTS_CODES

    for code in _TTS_CODES:
        assert "AI" in ANSWERING[code.split("-")[0]]
