"""What happens to a call that a daily limit stops, and what its owner is told (ARCHITECTURE §6.7)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select, update

from control_plane.builder import draft
from control_plane.compliance import gate as real
from control_plane.compliance.gate import Decision, ReasonCode
from control_plane.db.models import Agent, Call, CallBrief, Campaign, Event
from control_plane.metering import llm
from control_plane.notify import notices
from control_plane.scheduler import dialer
from control_plane.scheduler.dialer import Dialer, fire_now
from control_plane.services import calls
from control_plane.sim import fake_telephony
from control_plane.tenancy import with_scope
from core.config.schemas import AgentConfig
from core.config.settings import get_settings
from tests.compliance_world import clean_slate, roomy
from tests.connector_kit import API, http_client, signed_in
from tests.db import system_session

from tests.gate import providers_ready
from tests.test_inbound_routing import add, local, user_with
from tests.test_scheduler import NOON, _ready, brief_of, clock, gate, make_brief, make_workspace, status_of  # noqa: F401

_REQUIRE_READY = calls._require_ready
IST = ZoneInfo("Asia/Kolkata")
MIDNIGHT = datetime.combine((NOON + timedelta(days=1)).date(), datetime.min.time(), IST)
CAPS = [ReasonCode.USER_CAP_USD, ReasonCode.USER_CAP_CALLS, ReasonCode.USER_CAP_MINUTES, ReasonCode.GLOBAL_POOL_EXHAUSTED,
        ReasonCode.USER_CAP_TARGETS]


# -- 1. never at midnight -----------------------------------------------------


@pytest.mark.parametrize("code", CAPS)
async def test_a_timed_call_over_a_daily_limit_ends_and_never_rings_at_midnight(monkeypatch, clock, code):  # noqa: F811
    place = await make_workspace()
    gate(monkeypatch, Decision("defer", (code,), retry_at=MIDNIGHT))
    brief_id = await make_brief(place, kind="scheduled_intent")
    with fake_telephony(clock=clock) as fake:
        await Dialer(clock=clock).drain()
        assert await status_of(brief_id) == ("failed", str(code))
        clock.set(MIDNIGHT + timedelta(minutes=1))
        await Dialer(clock=clock).drain()
        assert fake.sip_requests == []


async def test_only_a_call_with_a_window_moves_into_the_next_days_window(monkeypatch, clock):  # noqa: F811
    place = await make_workspace()
    gate(monkeypatch, Decision("defer", (ReasonCode.USER_CAP_USD,), retry_at=MIDNIGHT))
    window = {"window": {"start": "10:30", "end": "17:00"}}
    brief_id = await make_brief(place, kind="scheduled_intent", schedule=window)
    with fake_telephony(clock=clock):
        await Dialer(clock=clock).drain()
    brief = await brief_of(brief_id)
    assert brief.status == "scheduled"
    assert brief.next_attempt_at.astimezone(IST) == MIDNIGHT + timedelta(hours=10, minutes=30)


@pytest.mark.parametrize("own_phone", [False, True])
@pytest.mark.parametrize("campaign", [True, False])
async def test_a_list_goes_on_the_next_morning_and_says_so_once(monkeypatch, clock, campaign, own_phone):  # noqa: F811
    place = await make_workspace()
    gate(monkeypatch, Decision("defer", (ReasonCode.USER_CAP_CALLS,), retry_at=MIDNIGHT))
    values = {"created_by": "api:launch", "priority": 100}
    if campaign:
        (listed,) = await add(Campaign(workspace_id=place[0], agent_id=place[1], name="Fee reminders"))
        values = {"campaign_id": listed}
    ids = [await make_brief(place, kind="scheduled_intent", **values) for _ in range(3)]
    if own_phone:
        async with system_session() as session:
            await session.execute(
                update(CallBrief).where(CallBrief.id.in_(ids)).values(requested_purpose="personal_self")
            )
    single = await make_brief(place, kind="scheduled_intent", created_by="api:launch", priority=50)
    for brief_id in [single, *([] if campaign else ids)]:  # as ``launch()`` makes them
        phone = (await brief_of(brief_id)).target_phone
        await add(Call(
            workspace_id=place[0], agent_id=place[1], brief_id=brief_id, direction="outbound", status="queued",
            phone_number=phone,
        ))
    with fake_telephony(clock=clock) as fake:
        await Dialer(clock=clock).drain()
        assert fake.sip_requests == []
    for brief_id in ids:
        brief = await brief_of(brief_id)
        assert brief.status == "scheduled" and brief.next_attempt_at.astimezone(IST) == MIDNIGHT + timedelta(hours=9)
    assert (await brief_of(single)).status == "failed"
    async with system_session() as session:
        events = (await session.execute(
            select(Event).where(Event.workspace_id == place[0], Event.type == "usage.cap_reached")
        )).scalars().all()
    (event,) = events
    said = notices.notice_for(event, "Asia/Kolkata")
    assert "3 calls" in said.body and "continue tomorrow from 09:00" in said.body and "calls for today" in said.body
    assert ("Fee reminders" in said.body) == campaign


async def test_the_gate_leaves_the_notice_about_a_list_to_the_dialer(mine, monkeypatch):
    person, phone, agent_id = mine
    monkeypatch.setattr(get_settings(), "self_daily_usd", 0.0)
    (listed,) = await add(Campaign(workspace_id=person.workspace_id, agent_id=agent_id, name="Mine"))
    place = (person.workspace_id, agent_id)
    brief_id = await make_brief(
        place, kind="scheduled_intent", campaign_id=listed, target_phone=phone, at=datetime.now(timezone.utc)
    )
    with with_scope(person.workspace_id), fake_telephony():
        claim = await fire_now(brief_id)
    assert claim.status == "deferred" and 9 <= claim.retry_at.astimezone(IST).hour < 21
    async with system_session() as session:
        (event,) = (await session.execute(
            select(Event).where(Event.workspace_id == person.workspace_id, Event.type == "usage.cap_reached")
        )).scalars()
        assert event.payload["count"] == 1


async def test_asking_early_for_a_planned_call_leaves_the_plan(monkeypatch, clock):  # noqa: F811
    place = await make_workspace()
    gate(monkeypatch, Decision("defer", (ReasonCode.USER_CAP_USD,), retry_at=MIDNIGHT))
    planned = NOON + timedelta(days=2)
    brief_id = await make_brief(place, kind="scheduled_intent", at=planned)
    with with_scope(place[0]), fake_telephony(clock=clock):
        await fire_now(brief_id, clock=clock)
    assert (await brief_of(brief_id)).next_attempt_at == planned


def _notice(type: str, payload: dict, tz: str | None):
    return notices.notice_for(Event(type=type, payload=payload), tz)


@pytest.mark.parametrize("campaign,told", [(None, True), ("c", False)])
def test_the_owner_hears_about_it_but_not_once_per_number_of_a_list(campaign, told):
    said = _notice("brief.failed", {
        "kind": "scheduled_intent", "failure_reason": "USER_CAP_USD", "run_at": NOON.isoformat(), "campaign_id": campaign,
    }, "Asia/Kolkata")
    assert (said is not None) == told
    if said:
        assert "daily limit reached" in said.title and "spending" in said.body
    assert _notice("brief.failed", {"kind": "scheduled_intent", "failure_reason": "NO_ANSWER"}, None) is None
    once = _notice("usage.cap_reached", {"reasons": ["USER_CAP_MINUTES"]}, None)
    assert "minutes" in once.body


# -- 2. it says why -------------------------------------------------------------


@pytest.fixture
async def mine(monkeypatch):
    """``(person, phone, agent)``: a user who may call their own phone, through the real gate."""
    monkeypatch.setattr(dialer, "can_dial", real.can_dial)  # not those of ``_ready``
    monkeypatch.setattr(calls, "_require_ready", _REQUIRE_READY)
    await clean_slate()
    await providers_ready()
    roomy(monkeypatch)
    monkeypatch.setattr(get_settings(), "shared_did", "+918000000001")
    phone = f"+91{local()}"
    person, _ = await user_with(phone)
    config = AgentConfig(name="Desk", goal="Help.").model_dump(mode="json")
    (agent_id,) = await add(Agent(workspace_id=person.workspace_id, name="Desk", config=config))
    return person, phone, agent_id


@pytest.fixture
def any_hour(monkeypatch):
    """Tests also run at night."""
    monkeypatch.setattr(get_settings(), "calling_window", "00:00-23:59:59.999999")


@pytest.fixture
async def client():
    async with http_client() as http:
        yield http


async def test_launching_a_call_over_the_limit_says_which_and_until_when(client, mine, monkeypatch):
    person, phone, agent_id = mine
    monkeypatch.setattr(get_settings(), "self_daily_usd", 0.0)
    with signed_in(person):
        made = (await client.post(f"{API}/calls", json={"agent_id": agent_id, "phone_number": phone})).json()
        why = made["why"]
        assert (why["kind"], why["codes"]) == ("refused", ["USER_CAP_USD"])
        (limit,) = why["limits"]
        assert (limit["meter"], limit["used"], limit["limit"]) == ("usd", 0, 0)
        resets = datetime.fromisoformat(limit["resets_at"]).astimezone(IST)
        assert (resets.hour, resets.minute) == (0, 0) and resets > datetime.now(timezone.utc)

        with with_scope(person.workspace_id), fake_telephony() as fake:
            async with system_session() as session:
                brief_id = (await session.get(Call, made["id"])).brief_id
            await fire_now(brief_id)
            assert fake.sip_requests == []
        shown = (await client.get(f"{API}/calls/{made['id']}")).json()
        assert shown["status"] == "failed" and shown["error"].startswith("Not called: daily limit reached.")
        assert "USER_CAP" not in shown["error"]
        assert (shown["why"]["kind"], shown["why"]["limits"][0]["meter"]) == ("refused", "usd")
        assert (await client.get(f"{API}/briefs/{brief_id}")).json()["why"]["codes"] == ["USER_CAP_USD"]
        used = (await client.get(f"{API}/usage")).json()["classes"]
        assert next(c for c in used if c["id"] == "self")["reached"] == ["usd"]


async def test_a_call_that_may_go_ahead_has_nothing_to_explain(client, mine, any_hour):
    person, phone, agent_id = mine
    with signed_in(person):
        made = (await client.post(f"{API}/calls", json={"agent_id": agent_id, "phone_number": phone})).json()
        assert made["why"] is None
        assert all(c["reached"] == [] for c in (await client.get(f"{API}/usage")).json()["classes"])


async def test_a_scheduled_brief_says_why_too(client, mine):
    person, _, agent_id = mine
    body = {
        "kind": "scheduled_intent", "agent_id": agent_id, "objective": "Ask.", "target": {"phone": "+919812300000"},
        "schedule": {"timezone": "Asia/Kolkata"},
    }
    with signed_in(person):
        made = (await client.post(f"{API}/briefs?schedule=true", json=body)).json()
        assert made["why"]["codes"] == ["NOT_APPROVED"] and made["why"]["limits"] == []
        assert (await client.post(f"{API}/briefs", json=body)).json()["why"] is None, "a draft calls nobody"


# -- 3. the assistant cannot be deleted -----------------------------------------


async def test_the_personal_assistant_cannot_be_deleted(client, mine):
    person, _, agent_id = mine
    with signed_in(person):
        assistant = (await client.get(f"{API}/personal/profile")).json()["personal_agent_id"]
        refused = await client.delete(f"{API}/agents/{assistant}")
        assert refused.status_code == 409 and "assistant" in refused.json()["detail"]
        assert (await client.get(f"{API}/agents/{assistant}")).json()["is_active"] is True
        assert (await client.delete(f"{API}/agents/{agent_id}")).status_code == 204


# -- 4. trying an agent that is switched off ------------------------------------


async def test_an_agent_that_is_off_may_call_its_owners_phone_and_nobody_else(client, mine, any_hour):
    person, phone, agent_id = mine
    async with system_session() as session:
        await session.execute(update(Agent).where(Agent.id == agent_id).values(is_active=False))
    target = {"kind": "scheduled_intent", "agent_id": agent_id, "objective": "Ask.", "schedule": {"timezone": "Asia/Kolkata"}}
    with signed_in(person):
        other = await client.post(f"{API}/calls", json={"agent_id": agent_id, "phone_number": "+919812300000"})
        assert other.status_code == 400 and "Activate it" in other.json()["detail"]
        assert (await client.post(f"{API}/briefs", json={**target, "target": {"phone": "+919812300000"}})).status_code == 400
        demo = {**target, "target": {"phone": phone}, "self_demo": True}
        assert (await client.post(f"{API}/briefs", json=demo)).status_code == 201
        assert (await client.post(f"{API}/briefs", json={**demo, "self_demo": False, "kind": "wakeup"})).status_code == 400
        made = await client.post(f"{API}/calls", json={"agent_id": agent_id, "phone_number": phone})
        assert made.status_code == 201 and made.json()["why"] is None, made.text
    async with system_session() as session:
        brief_id = (await session.execute(select(CallBrief.id).join(Call, Call.brief_id == CallBrief.id).where(
            Call.id == made.json()["id"]))).scalar_one()
    with with_scope(person.workspace_id), fake_telephony():
        claim = await fire_now(brief_id)
    assert claim.status == "dialing", claim


# -- 5. the draft says that no AI wrote it --------------------------------------


@pytest.mark.parametrize("error,reason", [
    (llm.BudgetExceeded("GLOBAL_POOL_EXHAUSTED", "x"), "platform_limit"),
    (llm.BudgetExceeded("USER_CAP_USD", "x"), "your_limit"), (RuntimeError("x"), "unavailable"), (None, None),
])
async def test_a_draft_says_whether_the_ai_wrote_it(client, mine, monkeypatch, error, reason):
    async def ask(_answers):
        if error:
            raise error
        return {}

    monkeypatch.setattr(draft, "_ask_model", ask)
    with signed_in(mine[0]):
        made = (await client.post(f"{API}/builder/draft", json={"about": "A dental clinic in Pune."})).json()
    assert made["fallback"] == reason
    assert any("standard script" in note for note in made["notes"]) == (reason is not None)
