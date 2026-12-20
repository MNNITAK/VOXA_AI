"""Who answers an inbound call, and what a forged caller ID can get (ARCHITECTURE §7.3, §10)."""

from __future__ import annotations

import itertools
import json
import uuid
from argparse import Namespace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from control_plane.db.models import (
    Agent, AgentFactSheet, Call, ConsentRecord, Contact, PhoneNumber, PlatformDnc, RateLimit, SystemFlag, UsageLedger, UserPhone,
    UserProfile, Workspace,
)
from control_plane.security.pin import hash_pin
from control_plane.services import routing, selftest
from control_plane.services.telephony import telephony
from core.config.enums import UnknownCallerPolicy
from core.config.prompt import AGENT_NAME
from core.config.schemas import AgentConfig
from core.config.settings import get_settings
from core.nlp import optout, reconsent
from core.nlp.reconsent import QUESTIONS
from scripts import inbound_number, sip_trunk
from tests.compliance_world import clean_slate, roomy
from tests.connector_kit import API, INTERNAL, SERVICE, add_account, http_client, new_person, signed_in
from tests.db import system_session
from tests.gate import dnd_list_exists, providers_ready, registered_number

PIN = "482915"
SECRET = "Asha's chemotherapy is on Tuesday"
_digits = itertools.count(9_400_000_001)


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


def local() -> str:
    """Ten digits; the tests put every prefix in front."""
    return str(next(_digits))


async def add(*rows):
    async with system_session() as session:
        session.add_all(rows)
        await session.flush()
        return [row.id for row in rows]


async def user_with(phone: str, *, pin: str | None = PIN, verified: bool = True, cooling: bool = False, **profile):
    """A user whose personal agent is full of things a stranger must not hear."""
    person = await new_person(pin_hash=hash_pin(pin) if pin else None, display_name="Asha Rao", **profile)
    config = AgentConfig(
        name="Asha's helper", goal=SECRET, system_prompt=SECRET, conversation_instructions=SECRET, end_call_message=SECRET,
        first_message=f"Hi Asha! {SECRET}", transfer_number="+919811111111", variables={"secret": SECRET},
    ).model_dump(mode="json")
    (agent_id,) = await add(Agent(workspace_id=person.workspace_id, name="Asha's helper", config=config))
    now = datetime.now(UTC)
    await add(UserPhone(
        workspace_id=person.workspace_id, user_id=person.user_id, e164=phone, is_primary=True,
        verified_at=now if verified else None, pending_claim_until=now + timedelta(hours=70) if cooling else None,
    ))
    async with system_session() as session:
        row = (await session.execute(select(UserProfile).where(UserProfile.user_id == person.user_id))).scalar_one()
        row.personal_agent_id = agent_id
    return person, agent_id


async def did(*, shared: bool = True, policy: str = "reject", person=None, agent_id=None) -> PhoneNumber:
    owner = person or await new_person()
    number = PhoneNumber(
        id=str(uuid.uuid4()), workspace_id=owner.workspace_id, e164=f"+9144{local()[2:]}", agent_id=agent_id, is_shared=shared,
        routing_strategy="by_caller_id" if shared else "fixed_agent", unknown_caller_policy=policy,
    )
    await add(number)
    return number


async def ring(client, number, caller, *, status: int = 200) -> dict:
    body = {"dialled": number.e164, "caller": caller, "room_name": f"in-{uuid.uuid4()}"}
    response = await client.post(f"{INTERNAL}/numbers/inbound/resolve", headers=SERVICE, json=body)
    assert response.status_code == status, response.text
    return response.json()


async def enter(client, ringing: dict, digits: str) -> dict:
    headers = {**SERVICE, "X-Call-Token": ringing["call_token"]}
    response = await client.post(
        f"{INTERNAL}/calls/{ringing['call_id']}/pin", headers=headers, json={"digits": digits}
    )
    assert response.status_code == 200, response.text
    return response.json()


async def end(client, ringing: dict, seconds: float) -> None:
    ended = datetime.now(UTC).timestamp()
    body = {
        "status": "completed", "transcript": [], "metrics": {"duration_s": seconds},
        "answered_at": ended - seconds, "ended_at": ended,
    }
    response = await client.post(
        f"{INTERNAL}/calls/{ringing['call_id']}/ended",
        headers={**SERVICE, "X-Call-Token": ringing["call_token"]}, json=body,
    )
    assert response.status_code < 300, response.text


async def call_of(ringing: dict) -> Call:
    async with system_session() as session:
        return await session.get(Call, ringing["call_id"])


async def booked(ringing: dict) -> dict[str, tuple[str, float]]:
    async with system_session() as session:
        rows = await session.execute(select(UsageLedger).where(UsageLedger.source_id == ringing["call_id"]))
        return {row.category: (row.pool, float(row.amount)) for row in rows.scalars()}


async def count(model, *where) -> int:
    async with system_session() as session:
        return (await session.execute(select(func.count()).select_from(model).where(*where))).scalar_one()


def tools(plan: dict) -> set[str]:
    return {tool["name"] for tool in plan["agent_config"]["tools"]}


# --------------------------------------------------------------------------- #
#  The shared number
# --------------------------------------------------------------------------- #


async def test_caller_id_finds_the_assistant_and_tells_nothing(client):
    phone = local()
    person, agent_id = await user_with(f"+91{phone}")
    ringing = await ring(client, await did(), f"0{phone}")
    plan = ringing["plan"]
    assert plan["guards"] == {"pin_required": True}
    assert (plan["workspace_id"], plan["principal"], plan["user_id"]) == (person.workspace_id, "user", person.user_id)
    assert tools(plan) == {"end_call", "request_pin", "opt_out"}
    assert plan["max_duration_s"] == plan["agent_config"]["max_call_duration_s"] == routing.UNVERIFIED_S
    assert plan["agent_config"]["first_message"] == routing.PIN_GREETING["hi" if "hi" in
        plan["agent_config"]["language"]["output_language"] else "en"]
    said = json.dumps(plan)
    for private in (SECRET, "Asha", "chemotherapy", "+919811111111"):
        assert private not in said
    call = await call_of(ringing)
    assert (call.phone_number, call.agent_id, call.pin_verified_at) == (f"+91{phone}", agent_id, None)
    assert {pool for pool, _ in (await booked(ringing)).values()} == {"platform"}
    assert await count(Contact, Contact.workspace_id == person.workspace_id) == 0


@pytest.mark.parametrize("form", ["0{}", "91{}", "+91{}", "{}", "0091{}", "sip_0{}", "sip:+91{}@198.51.100.7", "+91 {}"])
async def test_every_spelling_of_a_number_is_the_same_user(client, form):
    phone = local()
    person, _ = await user_with(f"+91{phone}")
    ringing = await ring(client, await did(), form.format(phone))
    assert ringing["plan"]["workspace_id"] == person.workspace_id
    assert (await call_of(ringing)).phone_number == f"+91{phone}"


@pytest.mark.parametrize("state", [{"verified": False}, {"cooling": True}])
async def test_a_number_that_is_not_proven_yet_is_unknown(client, state):
    phone = local()
    person, _ = await user_with(f"+91{phone}", **state)
    await ring(client, await did(), f"0{phone}", status=409)
    ringing = await ring(client, await did(policy="info_agent"), f"0{phone}")
    assert ringing["plan"]["workspace_id"] != person.workspace_id


@pytest.mark.parametrize("caller", [None, "", "anonymous", "sip_anonymous", "Restricted", "+1", "0" * 40, "+14155550123"])
async def test_unknown_callers_meet_the_info_agent(client, caller):
    number = await did(policy="info_agent")
    plan = (ringing := await ring(client, number, caller))["plan"]
    assert (plan["workspace_id"], plan["principal"], plan["user_id"]) == (number.workspace_id, "third_party", None)
    assert plan["guards"] == {} and plan["max_duration_s"] == routing.UNVERIFIED_S
    assert tools(plan) == {"end_call", "allow_calls", "opt_out"}
    call = await call_of(ringing)
    assert (call.agent_id, call.contact_id) == (None, None)
    assert await count(Contact, Contact.workspace_id == number.workspace_id) == 0
    await ring(client, await did(), caller, status=409)


async def test_a_user_whose_assistant_is_gone_is_unknown(client):
    phone = local()
    _, agent_id = await user_with(f"+91{phone}")
    async with system_session() as session:
        (await session.get(Agent, agent_id)).is_active = False
    await ring(client, await did(), f"0{phone}", status=409)


# --------------------------------------------------------------------------- #
#  The PIN
# --------------------------------------------------------------------------- #


async def test_the_pin_opens_the_assistant_at_the_users_expense(client):
    phone = local()
    person, agent_id = await user_with(f"+91{phone}", timezone="Asia/Dubai")
    await add(AgentFactSheet(
        workspace_id=person.workspace_id, agent_id=agent_id, draft=SECRET, approved=f"Fee: {SECRET}", status="approved",
    ))
    ringing = await ring(client, await did(), f"0{phone}")
    assert SECRET not in str(ringing)
    assert ringing["plan"]["timezone"] == "Asia/Kolkata", "where they live is theirs to know"
    wrong = await enter(client, ringing, "111222")
    assert (wrong["ok"], wrong["retry"], wrong["plan"], wrong["context"]) == (False, True, None, None)
    assert (await call_of(ringing)).call_metadata["plan"] == ringing["plan"]

    right = await enter(client, ringing, PIN)
    assert right["ok"] and "Asha Rao" in right["context"]
    plan = right["plan"]
    assert f"Fee: {SECRET}" in plan["extra_context"]
    assert plan["guards"] == {} and plan["call_id"] == ringing["call_id"]
    assert plan["timezone"] == "Asia/Dubai"
    assert plan["agent_config"]["goal"] == SECRET and "opt_out" in tools(plan)
    assert plan["max_duration_s"] == plan["agent_config"]["max_call_duration_s"] == 600
    call = await call_of(ringing)
    assert call.call_metadata["plan"] == plan and call.pin_verified_at is not None
    usage = await booked(ringing)
    assert {pool for pool, _ in usage.values()} == {"self"} and usage["seconds"][1] == 600
    assert (await enter(client, ringing, PIN))["plan"] == plan, "the first answer may have been lost"

    await end(client, ringing, 60)
    usage = await booked(ringing)
    assert usage["seconds"] == ("self", 60)


async def test_without_the_pin_the_platform_pays(client):
    phone = local()
    await user_with(f"+91{phone}")
    ringing = await ring(client, await did(), f"0{phone}")
    await end(client, ringing, 30)
    assert (await booked(ringing))["seconds"] == ("platform", 30)
    late = await client.post(
        f"{INTERNAL}/calls/{ringing['call_id']}/pin", json={"digits": PIN},
        headers={**SERVICE, "X-Call-Token": ringing["call_token"]},
    )
    assert late.status_code >= 400


async def test_wrong_pins_lock_the_shared_number_too(client):
    phone = local()
    await user_with(f"+91{phone}")
    number = await did()
    ringing = await ring(client, number, f"0{phone}")
    answers = [await enter(client, ringing, "111222") for _ in range(3)]
    assert [a["retry"] for a in answers] == [True, True, False]
    # The right PIN, in another call and with the number spelt another way.
    again = await enter(client, await ring(client, number, f"+91{phone}"), PIN)
    assert (again["ok"], again["plan"]) == (False, None) and "too many" in again["message"]


@pytest.mark.parametrize("profile", [{"pin": None}, {"require_pin_inbound": False}])
async def test_there_is_no_way_around_the_pin(client, profile):
    """Not even for a user who set none, or switched it off for calls to their own number."""
    phone = local()
    await user_with(f"+91{phone}", **profile)
    ringing = await ring(client, await did(), f"0{phone}")
    assert ringing["plan"]["guards"] == {"pin_required": True}
    assert SECRET not in json.dumps(ringing)
    if "pin" in profile:
        answer = await enter(client, ringing, PIN)
        assert (answer["ok"], answer["retry"], answer["plan"]) == (False, False, None)


async def test_tools_stay_closed_before_the_pin_whatever_the_settings(client):
    phone = local()
    person, _ = await user_with(f"+91{phone}", require_pin_inbound=False)
    await add_account(person, "weather", credentials={})
    ringing = await ring(client, await did(), f"0{phone}")
    call = ringing["call_id"], {**SERVICE, "X-Call-Token": ringing["call_token"]}
    assert "weather" not in json.dumps(ringing["plan"])
    asked = {"call_id": ringing["call_id"], "tool": "weather.forecast", "arguments": {"place": "Pune"}}
    before = await client.post(f"{INTERNAL}/tools/execute", json=asked, headers=call[1])
    assert before.json()["status"] == "pin_required", before.text
    plan = (await enter(client, ringing, PIN))["plan"]
    assert "weather.forecast" in tools(plan)


async def test_a_user_with_no_budget_left_keeps_the_short_call(client, monkeypatch):
    phone = local()
    await user_with(f"+91{phone}")
    ringing = await ring(client, await did(), f"0{phone}")
    monkeypatch.setattr(get_settings(), "self_daily_usd", 0.0001)
    answer = await enter(client, ringing, PIN)
    assert answer["ok"] and answer["plan"]["max_duration_s"] == routing.UNVERIFIED_S
    assert {pool for pool, _ in (await booked(ringing)).values()} == {"platform"}


# --------------------------------------------------------------------------- #
#  What a forged caller ID can use up
# --------------------------------------------------------------------------- #


async def test_one_number_gets_five_unverified_calls_a_day(client):
    number, caller = await did(policy="info_agent"), local()
    forms = ("0{}", "+91{}", "91{}", "{}", "sip_0{}")
    for form in forms:
        await ring(client, number, form.format(caller))
    refused = await ring(client, number, f"0{caller}", status=409)
    assert "CALLER_CAP_CALLS" in refused["detail"]
    await ring(client, number, f"0{local()}")
    # Everybody who withholds their number is one caller.
    for withheld in (None, "anonymous", "", "unknown", "Private"):
        await ring(client, number, withheld)
    await ring(client, number, "anonymous", status=409)


async def test_calls_with_the_pin_do_not_count(client):
    phone = local()
    await user_with(f"+91{phone}")
    number = await did()
    for _ in range(routing.UNVERIFIED_PER_DAY + 2):
        ringing = await ring(client, number, f"0{phone}")
        assert (await enter(client, ringing, PIN))["ok"]
        await end(client, ringing, 5)
    async with system_session() as session:
        left = (await session.execute(select(RateLimit).where(RateLimit.key == f"inbound:+91{phone}"))).scalar_one()
    assert left.count == 0


# --------------------------------------------------------------------------- #
#  A workspace's own number
# --------------------------------------------------------------------------- #


async def test_a_fixed_agent_treats_its_owner_as_the_user_only_behind_a_pin(client):
    async def principal(**profile) -> tuple:
        phone = local()
        person, agent_id = await user_with(f"+91{phone}", **profile)
        number = await did(shared=False, person=person, agent_id=agent_id)
        plan = (await ring(client, number, f"0{phone}"))["plan"]
        assert plan["guards"] == {} and plan["agent_config"]["goal"] == SECRET
        stranger = (await ring(client, number, f"0{local()}"))["plan"]
        assert (stranger["principal"], stranger["user_id"]) == ("third_party", None)
        return plan["principal"], plan["user_id"] == person.user_id

    assert await principal() == ("user", True)
    # A caller ID alone would be enough for them, so it counts for nothing.
    assert await principal(pin=None) == ("third_party", False)
    assert await principal(require_pin_inbound=False) == ("third_party", False)


async def test_contacts_are_kept_in_one_form_and_never_without_a_number(client):
    person, agent_id = await user_with(f"+91{local()}")
    number, caller = await did(shared=False, person=person, agent_id=agent_id), local()
    for form in ("0{}", "+91{}", "91{}", "{}"):
        await ring(client, number, form.format(caller))
    for withheld in ("anonymous", None, "Restricted"):
        await ring(client, number, withheld)
    async with system_session() as session:
        rows = await session.execute(select(Contact.phone_number).where(Contact.workspace_id == person.workspace_id))
        assert list(rows.scalars()) == [f"+91{caller}"]


async def test_an_opt_out_from_one_form_holds_for_all_and_can_be_taken_back(client, monkeypatch):
    person, agent_id = await user_with(f"+91{local()}")
    async with system_session() as session:
        (await session.get(Workspace, person.workspace_id)).trust_level = "approved"
    monkeypatch.setattr(get_settings(), "calling_window", "00:00-23:59:59.999999")
    await registered_number(person.workspace_id, f"+9144{local()[2:]}")
    await dnd_list_exists()
    caller = local()
    ringing = await ring(client, await did(shared=False, person=person, agent_id=agent_id), f"0{caller}")
    said = {"call_id": ringing["call_id"], "confirmed": True, "question": optout.QUESTIONS["en"], "reply": "Yes, stop."}
    headers = {**SERVICE, "X-Call-Token": ringing["call_token"]}
    assert (await client.post(f"{INTERNAL}/optout", headers=headers, json=said)).json() == {"scope": "platform"}
    with signed_in(person):
        other = (await client.post(f"{API}/compliance/check", json={"phone": local()})).json()
        assert other["verdict"] == "allow", other
        for form in (f"0{caller}", f"91{caller}", f"+91{caller}", caller):
            verdict = (await client.post(f"{API}/compliance/check", json={"phone": form})).json()
            assert verdict["verdict"] == "block" and "ON_DNC" in verdict["reasons"], form

    # The agent of a customer may not take it back, even with the right words.
    yes = {"question": QUESTIONS["en"], "reply": "Yes."}
    url = f"{INTERNAL}/reconsent"
    assert (await client.post(url, headers=headers, json={"call_id": ringing["call_id"], **yes})).status_code == 403

    ringing = await ring(client, await did(policy="info_agent"), caller)
    headers = {**SERVICE, "X-Call-Token": ringing["call_token"]}
    for bad in ({"reply": "Maybe"}, {"reply": "No"}, {"question": "Do you like tea?"}, {"question": optout.QUESTIONS["en"]}):
        body = {"call_id": ringing["call_id"], **yes, **bad}
        assert (await client.post(url, headers=headers, json=body)).status_code == 422, bad
    blocked = PlatformDnc.phone == f"+91{caller}", PlatformDnc.cleared_at.is_(None)
    assert await count(PlatformDnc, *blocked) == 1
    assert (await client.post(url, headers=headers, json={"call_id": ringing["call_id"], **yes})).status_code == 200
    assert await count(PlatformDnc, *blocked) == 0
    assert await count(ConsentRecord, ConsentRecord.phone == f"+91{caller}", ConsentRecord.status == "granted") == 1
    # Caller ID can be forged: who they opted out of still may not call, and cannot just delete that.
    with signed_in(person):
        verdict = (await client.post(f"{API}/compliance/check", json={"phone": caller})).json()
        assert "ON_DNC" in verdict["reasons"]
        (entry,) = (await client.get(f"{API}/compliance/dnc")).json()
        assert (await client.delete(f"{API}/compliance/dnc/{entry['id']}")).status_code == 409


@pytest.mark.parametrize("question", QUESTIONS.values())
def test_the_two_questions_are_never_mixed_up(question):
    """Both look for a yes in the same transcript, and mean the opposite by it."""
    assert not optout.is_question(question)
    assert not any(reconsent.is_question(q) for q in optout.QUESTIONS.values())
    turns = [("agent", question), ("user", "Yes"), ("agent", "Thank you, goodbye.")]
    assert optout.read(turns).verdict == "nothing"
    assert reconsent.read(turns) == (question, "Yes")
    assert reconsent.read([*turns[:1], ("agent", "Anything else?"), turns[1]]) == (question, "")


# --------------------------------------------------------------------------- #
#  Setting it up, and the self-test
# --------------------------------------------------------------------------- #


async def test_only_an_admin_shares_a_number(client):
    from control_plane.api import deps
    from control_plane.api.deps import TenantScope
    from control_plane.main import app

    person, agent_id = await user_with(f"+91{local()}")
    number = await did(shared=False, person=person, agent_id=agent_id)
    share = {"routing_strategy": "by_caller_id", "unknown_caller_policy": "info_agent"}
    url = f"{API}/admin/numbers/{number.id}"
    with signed_in(person):
        assert (await client.patch(url, json=share)).status_code == 403
        await client.patch(f"{API}/numbers/{number.id}", json=share)
        (row,) = (await client.get(f"{API}/numbers")).json()
        assert (row["routing_strategy"], row["unknown_caller_policy"]) == ("fixed_agent", "reject")
    boss = TenantScope(workspace_id=person.workspace_id, source="identity", user_id=person.user_id, is_platform_admin=True)
    app.dependency_overrides[deps.identify] = lambda: boss
    try:
        row = (await client.patch(url, json=share)).json()
        assert (row["routing_strategy"], row["is_shared"]) == ("by_caller_id", True)
        assert (await client.get(f"{url}/selftest")).status_code == 200
        row = (await client.patch(url, json={"routing_strategy": "fixed_agent"})).json()
        assert (row["routing_strategy"], row["is_shared"]) == ("fixed_agent", False)
    finally:
        app.dependency_overrides.pop(deps.identify, None)


TRUNK = {"id": "ST_in", "name": "in", "numbers": [], "allowed_addresses": ["198.51.100.0/24"], "auth": False}
RULE = {"id": "SDR_1", "name": "r", "trunk_ids": ["ST_in"], "agents": [AGENT_NAME]}


@pytest.fixture
def livekit(monkeypatch):
    """What LiveKit is set up with. No test asks the real one."""
    found = {"trunks": [dict(TRUNK)], "rules": [dict(RULE)]}

    async def list_inbound():
        if isinstance(found.get("error"), Exception):
            raise found["error"]
        return found

    settings = telephony.settings.model_copy(
        update={"livekit_url": "wss://fake", "livekit_api_key": "k", "livekit_api_secret": "s"}
    )
    monkeypatch.setattr(telephony, "settings", settings)
    monkeypatch.setattr(telephony, "list_inbound", list_inbound)
    return found


async def probe(number) -> dict[str, str]:
    async with system_session() as session:
        report = await selftest.run(session, await session.get(PhoneNumber, number.id))
    states = {hop.name: hop.status for hop in report.hops}
    assert report.ok == ("failed" not in states.values())
    return states





async def beat(client, registered) -> None:
    sent = await client.post(f"{INTERNAL}/worker/heartbeat", headers=SERVICE, json={"registered": registered})
    assert sent.status_code == 204


async def test_the_selftest_follows_a_call_hop_by_hop(client, livekit):
    number = await did(policy="info_agent")
    assert (await probe(number))["worker"] == "failed", "no worker ever"
    await beat(client, None)
    assert (await probe(number))["worker"] == "unknown"
    await beat(client, False)
    await beat(client, True)
    before = await count(Call), await count(RateLimit)
    good = {"number": "ok", "trunk": "ok", "dispatch_rule": "ok", "worker": "ok", "agent": "ok", "keypad": "unknown"}
    assert await probe(number) == good
    assert (await count(Call), await count(RateLimit)) == before, "it creates nothing"

    for trunk, status in (
        ({"numbers": ["+14155550000"]}, "failed"), ({"numbers": [f"0{number.e164[3:]}"]}, "ok"),
        ({"allowed_addresses": []}, "warning"), ({"allowed_addresses": ["0.0.0.0/0"]}, "warning"),
        ({"allowed_addresses": [], "auth": True}, "ok"),
    ):
        livekit["trunks"] = [{**TRUNK, **trunk}]
        assert (await probe(number))["trunk"] == status, trunk
    livekit["trunks"] = [dict(TRUNK)]
    for rules, status in (([], "failed"), ([{**RULE, "trunk_ids": ["ST_other"]}], "failed"),
                          ([{**RULE, "agents": []}], "failed"), ([{**RULE, "trunk_ids": []}], "ok")):
        livekit["rules"] = rules
        assert (await probe(number))["dispatch_rule"] == status, rules
    livekit["error"] = TimeoutError()
    states = await probe(number)
    assert (states["trunk"], states["dispatch_rule"]) == ("unknown", "unknown")


async def test_the_selftest_sees_a_dead_worker_and_a_pin_that_arrived(client, livekit):
    phone = local()
    await user_with(f"+91{phone}")
    number = await did()
    await enter(client, await ring(client, number, f"0{phone}"), PIN)
    assert (await probe(number))["keypad"] == "ok"
    assert (await probe(await did()))["keypad"] == "unknown", "that was another number"
    await beat(client, True)
    async with system_session() as session:
        row = await session.get(SystemFlag, selftest.HEARTBEAT)
        old = (datetime.now(UTC) - timedelta(minutes=2)).isoformat()
        row.value = {"at": old, "registered_at": old}
    assert (await probe(number))["worker"] == "failed"
    await beat(client, False)
    assert (await probe(number))["worker"] == "failed", "running, but LiveKit does not know it"


async def test_the_server_command_sets_up_the_shared_number(client, livekit):
    shared, own = await did(), await did(shared=False)
    spelt = f"0{shared.e164[3:]}"
    assert await inbound_number.set_strangers(spelt, UnknownCallerPolicy.INFO_AGENT) == shared.e164
    assert (await ring(client, shared, None))["plan"]["agent_config"]["name"] == "Voxa"
    assert [hop.name for hop in (await inbound_number.check_hops(spelt)).hops][0] == "number"
    for number in (own.e164, "+919000000000"):
        with pytest.raises(LookupError):
            await inbound_number.set_strangers(number, UnknownCallerPolicy.INFO_AGENT)


@pytest.mark.parametrize("addresses", ["", "0.0.0.0/0", "::/0", "sip.vobiz.ai", "198.51.100.7, 0.0.0.0/0"])
async def test_the_trunk_command_never_opens_the_trunk(addresses, monkeypatch):
    async def allow(*_args):
        raise AssertionError("nothing may be sent")

    monkeypatch.setattr(telephony, "allow_addresses", allow)
    with pytest.raises(SystemExit):
        await sip_trunk.allow_addresses(Namespace(trunk_id="ST_in", addresses=addresses))


async def test_the_trunk_is_restricted_to_the_addresses_given(monkeypatch, capsys):
    sent = []

    class Sip:
        async def update_sip_inbound_trunk(self, request):
            sent.append(request)
            return SimpleNamespace(allowed_addresses=list(request.update.allowed_addresses.set))

    monkeypatch.setattr(telephony, "_client", lambda: SimpleNamespace(sip=Sip()))
    await sip_trunk.allow_addresses(Namespace(trunk_id="ST_in", addresses="198.51.100.7, 198.51.100.64/27"))
    (request,) = sent
    assert request.sip_trunk_id == "ST_in" and list(request.update.allowed_addresses.set) == ["198.51.100.7", "198.51.100.64/27"]
    assert not request.update.numbers.set, "nothing else changes"
    assert "198.51.100.64/27" in capsys.readouterr().out


async def test_a_customer_is_not_told_about_our_servers(client, livekit):
    person, agent_id = await user_with(f"+91{local()}")
    number = await did(shared=False, person=person, agent_id=agent_id)
    livekit["trunks"] = [{**TRUNK, "allowed_addresses": []}]
    livekit["rules"] = []
    with signed_in(person):
        report = (await client.get(f"{API}/numbers/{number.id}/selftest")).json()
        assert report["ok"] is False
        said = json.dumps(report)
        assert "ST_in" not in said and "scripts" not in said and "internet" not in said and "heartbeat" not in said
        async with system_session() as session:
            (await session.get(PhoneNumber, number.id)).agent_id = None
        hops = {h["name"]: h for h in (await client.get(f"{API}/numbers/{number.id}/selftest")).json()["hops"]}
        assert hops["agent"]["status"] == "failed" and "no agent" in hops["agent"]["detail"]
