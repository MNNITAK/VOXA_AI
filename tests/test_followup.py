"""Calling leads again (§11.2 B4): the rules and their limits, the owner's changes, do-not-call."""

from __future__ import annotations

import asyncio
import random
from datetime import timedelta
from zoneinfo import ZoneInfo

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from control_plane.business import queries
from control_plane.compliance import gate, suppression
from control_plane.db.models import (
    DEFAULT_WORKSPACE_ID,
    Agent,
    Call,
    CallBrief,
    Contact,
    DncEntry,
    Event,
    FollowUpRun,
    Lead,
    LeadPolicy,
    PlatformDnc,
    Workspace,
)
from control_plane.db.session import session_scope
from control_plane.jobs import ClaimedJob
from control_plane.leads import feature, followup, followup_feature, service
from control_plane.leads.calls import SIGNALS_KEY
from control_plane.leads.schemas import FollowUpPolicy, LeadPolicyIO, LeadSignals
from control_plane.scheduler import dialer
from control_plane.scheduler.dialer import Dialer
from control_plane.sim import Dial, Outcome, fake_telephony
from control_plane.tenancy import with_scope
from core.config.settings import get_settings
from core.utils.clock import FakeClock, system_clock
from tests.calls import park_other_dials
from tests.compliance_world import NOW, clean_slate, make_world, number, roomy
from tests.db import system_session
from tests.gate import dnd_list_exists

API = "/api/v1/leads"
HOT = {"intent": 1, "timeline": 1, "budget": 1, "authority": 1}
WARM = {"intent": 1, "timeline": 1}


@pytest.fixture(autouse=True)
async def _ready(monkeypatch):
    await clean_slate()
    await park_other_dials()
    await dnd_list_exists()
    roomy(monkeypatch)
    monkeypatch.setattr(get_settings(), "compliance_allow_promotional", True)
    assert dialer.can_dial is gate.can_dial


@pytest.fixture
async def world():
    world = await make_world()
    await switch(world, enabled=True)
    return world


async def switch(world, **followup_policy) -> None:
    with world.scope():
        async with session_scope() as session:
            await service.set_policy(session, LeadPolicyIO(followup=FollowUpPolicy(**followup_policy)))


async def make_lead(world, signals: dict = HOT, *, phone: str | None = None, at=NOW, **fields) -> str:
    """Somebody an agent has just spoken with, scored."""
    async with system_session() as session:
        contact = Contact(workspace_id=world.workspace_id, phone_number=phone or number(), name="Meera")
        session.add(contact)
        await session.flush()
        lead = Lead(
            workspace_id=world.workspace_id, contact_id=contact.id, agent_id=world.agent_id, stage="contacted",
            signals=LeadSignals(**signals).model_dump(), last_interaction_at=at, interactions=1, **fields,
        )
        session.add(lead)
    with world.scope():
        async with session_scope() as session:
            locked = await service.lock(session, lead.id)
            await service.rescore(session, locked, (await service.get_policy(session)).scoring)
    return lead.id


async def review(world, lead_id: str, *, now=NOW, fresh: bool = True) -> Lead:
    with world.scope():
        await followup.review_now(lead_id, now=now, fresh=fresh)
    return await the_lead(lead_id)


async def the_lead(lead_id: str) -> Lead:
    async with system_session() as session:
        return await session.get(Lead, lead_id)


async def rows(model, lead_id: str) -> list:
    async with system_session() as session:
        return list(
            (await session.execute(select(model).where(model.lead_id == lead_id).order_by(model.created_at))).scalars()
        )


async def statuses(lead_id: str) -> list[str]:
    return [brief.status for brief in await rows(CallBrief, lead_id)]


async def ring(world, lead_id: str, fake, outcome: Outcome) -> Lead:
    """Dial the waiting recall when it is due, and do what its events lead to."""
    (brief,) = [b for b in await rows(CallBrief, lead_id) if b.status == "scheduled"]
    clock = FakeClock(brief.next_attempt_at)
    fake.default = Dial(outcome, ring_s=0)
    await Dialer(clock=clock).drain()
    (brief,) = [b for b in await rows(CallBrief, lead_id) if b.id == brief.id]
    async with system_session() as session:
        call = (await session.execute(select(Call).where(Call.brief_id == brief.id))).scalar_one()
    with world.scope():
        await feature.run_rescore(ClaimedJob(1, "", {"call_id": call.id}, world.workspace_id, 1, 3, "o"))
    return await review(world, lead_id, now=clock.now())


# -- the rules ----------------------------------------------------------------


async def test_off_by_default_nobody_is_called():
    world = await make_world()
    lead = await review(world, await make_lead(world))
    assert await rows(CallBrief, lead.id) == [] and lead.next_followup_at is None
    assert LeadPolicyIO().followup.enabled is False


async def test_a_hot_lead_is_called_again_after_hours_through_the_gate(world):
    lead = await review(world, await make_lead(world))
    (brief,) = await rows(CallBrief, lead.id)
    assert (brief.kind, brief.created_by, brief.requested_purpose, brief.retry_max) == (
        "recall", followup.ENGINE, "promotional", 0,
    )
    assert brief.run_at == lead.next_followup_at >= NOW + timedelta(hours=4)
    await review(world, lead.id)  # the same event twice
    assert len(await rows(CallBrief, lead.id)) == 1


async def test_the_home_page_shows_each_planned_call_once(world):
    async def home():
        with world.scope():
            async with session_scope() as session:
                found = await queries.followups(session, NOW)
                return found.total, [(item.at, item.name, item.lead_id) for item in found.items]

    lead_id = await make_lead(world)
    assert await home() == (0, [])
    recall = (await review(world, lead_id)).next_followup_at
    assert await home() == (1, [(recall, "Meera", lead_id)])

    # The owner's own time takes its place.
    at = NOW + timedelta(days=1)
    with world.scope():
        async with session_scope() as session:
            await followup.call_lead(session, lead_id, at=at, note="", now=NOW)
        await followup.sweep(lead_id, now=NOW)
    assert await home() == (1, [(at, "Meera", lead_id)])


async def test_two_jobs_at_once_plan_one_recall(world):
    lead_id = await make_lead(world)
    await asyncio.gather(*(review(world, lead_id) for _ in range(4)))
    assert len(await rows(CallBrief, lead_id)) == len(await rows(FollowUpRun, lead_id)) == 1


async def test_a_hot_lead_that_never_answers_is_called_twice_and_left_alone(world):
    lead = await review(world, await make_lead(world))
    with fake_telephony(clock=FakeClock(NOW)) as fake:
        lead = await ring(world, lead.id, fake, Outcome.NO_ANSWER)
        assert (lead.auto_recalls_total, lead.followup_state) == (1, "active")
        lead = await ring(world, lead.id, fake, Outcome.NO_ANSWER)
        assert len(fake.sip_requests) == 2
    assert (lead.auto_recalls_total, lead.followup_state, lead.next_followup_at) == (2, "parked", None)
    assert [(r.rule, r.step, r.status) for r in await rows(FollowUpRun, lead.id)] == [
        ("hot_recall", 1, "done"), ("hot_recall", 2, "done"),
    ]
    assert (await review(world, lead.id, fresh=False)).followup_state == "parked"


async def test_a_warm_lead_is_called_after_days_and_the_total_has_a_limit(world):
    lead_id = await make_lead(world, WARM, auto_recalls_total=3)
    lead = await review(world, lead_id)
    assert lead.next_followup_at >= NOW + timedelta(days=2)
    with fake_telephony(clock=FakeClock(NOW)) as fake:
        lead = await ring(world, lead_id, fake, Outcome.NO_ANSWER)
    assert (lead.auto_recalls_total, lead.followup_state) == (4, "parked"), "four for good, whatever the rule"
    assert len(await rows(CallBrief, lead_id)) == 1


async def test_cold_booked_and_declined_leads_are_not_called(world):
    cold = await review(world, await make_lead(world, {"intent": 0.5}))
    booked = await review(world, await make_lead(world, HOT | {"booked": True}))
    declined = await review(world, await make_lead(world, HOT | {"not_interested": True}))
    assert [x.followup_state for x in (cold, booked, declined)] == ["parked", "stopped", "stopped"]
    for lead in (cold, booked, declined):
        assert await rows(CallBrief, lead.id) == []


async def test_a_demo_lead_is_called_without_approval():
    world = await make_world(trust="sandbox", did=False)
    await switch(world, enabled=True)
    lead = await review(world, await make_lead(world, phone=world.own_phone, is_demo=True))
    (brief,) = await rows(CallBrief, lead.id)
    assert brief.self_demo
    with fake_telephony(clock=FakeClock(NOW)) as fake:
        lead = await ring(world, lead.id, fake, Outcome.NO_ANSWER)
        assert fake.sip_requests == [world.own_phone]
    assert lead.auto_recalls_total == 1


async def test_a_new_conversation_moves_the_recall(world):
    lead = await review(world, await make_lead(world))
    later = NOW + timedelta(hours=2)
    async with system_session() as session:
        (await session.get(Lead, lead.id)).last_interaction_at = later
    lead = await review(world, lead.id, now=later + timedelta(minutes=1))
    assert await statuses(lead.id) == ["cancelled", "scheduled"]
    assert lead.next_followup_at >= later + timedelta(hours=4)
    assert len(await rows(FollowUpRun, lead.id)) == 1, "nobody was rung, so it is still the first step"


async def test_what_the_gate_refuses_is_not_tried_again(world, monkeypatch):
    monkeypatch.setattr(get_settings(), "compliance_allow_promotional", False)
    lead = await review(world, await make_lead(world))
    (brief,) = await rows(CallBrief, lead.id)
    with fake_telephony(clock=FakeClock(NOW)) as fake:
        await Dialer(clock=FakeClock(brief.next_attempt_at)).drain()
        assert not fake.sip_requests
    with world.scope():
        await followup.after_brief(brief.id, now=brief.next_attempt_at)
    lead = await the_lead(lead.id)
    (run,) = await rows(FollowUpRun, lead.id)
    assert (run.status, run.reason, lead.followup_state) == ("skipped", "PROMOTIONAL_NOT_ALLOWED", "parked")
    assert lead.auto_recalls_total == 0


async def test_switching_it_off_takes_the_recalls_back(world):
    lead = await review(world, await make_lead(world))
    await switch(world, enabled=False)
    with world.scope():
        await followup_feature.run_stop_all(ClaimedJob(1, "", {}, world.workspace_id, 1, 3, "o"))
    assert await statuses(lead.id) == ["cancelled"]


async def test_a_lead_without_its_agent_is_not_called(world):
    lead_id = await make_lead(world)
    async with system_session() as session:
        (await session.get(Agent, world.agent_id)).is_active = False
    lead = await review(world, lead_id)
    (run,) = await rows(FollowUpRun, lead_id)
    assert (run.status, run.reason, lead.followup_state) == ("skipped", "AGENT_NOT_READY", "parked")


async def test_a_recall_the_owner_cancels_pauses_the_lead(world):
    from control_plane.briefs import service as briefs

    lead = await review(world, await make_lead(world))
    (brief,) = await rows(CallBrief, lead.id)
    with world.scope():
        async with session_scope() as session:
            await briefs.cancel(session, brief.id)
        await followup.after_brief(brief.id, now=NOW)
    assert (await the_lead(lead.id)).followup_state == "paused"
    assert await statuses(lead.id) == ["cancelled"]


# -- do not call --------------------------------------------------------------


@pytest.mark.parametrize("where", ["contact", "workspace", "platform"])
async def test_no_recall_for_somebody_who_must_not_be_called(world, where):
    phone = number()
    lead_id = await make_lead(world, phone=phone)
    async with system_session() as session:
        if where == "contact":
            found = await session.execute(select(Contact).where(Contact.phone_number == phone))
            found.scalar_one().do_not_call = True
        elif where == "workspace":
            session.add(DncEntry(workspace_id=world.workspace_id, phone=phone, source="manual"))
        else:
            session.add(PlatformDnc(phone=phone, source="opt_out_confirmed"))
    lead = await review(world, lead_id)
    assert lead.followup_state == "stopped" and await rows(CallBrief, lead_id) == []
    with world.scope():
        async with session_scope() as session:
            with pytest.raises(followup.Refused):
                await followup.call_lead(session, lead_id, at=None, note="", now=NOW)


@pytest.mark.parametrize("confirmed", [True, False])
async def test_an_opt_out_on_a_call_stops_the_lead_at_once(world, confirmed):
    phone, other = number(), await make_world()
    lead = await review(world, await make_lead(world, phone=phone))
    theirs = await make_lead(other, phone=phone)
    async with system_session() as session:
        call = Call(workspace_id=world.workspace_id, direction="outbound", phone_number=phone, status="in_progress")
        session.add(call)
    question = "Should all calls to this number stop?"
    with world.scope():
        assert confirmed == await suppression.opt_out(
            call.id, confirmed=confirmed, question=question, reply="Yes, please stop." if confirmed else "hm", now=NOW
        )
    lead = await the_lead(lead.id)
    assert (lead.score, lead.followup_state, lead.next_action[:11]) == (0, "stopped", "Do not call")
    assert await statuses(lead.id) == ["cancelled"]
    assert (await the_lead(theirs)).score == (0 if confirmed else 70)


# -- the owner, through the API (the caller is the default workspace) ----------


@pytest.fixture
async def client():
    from control_plane.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


@pytest.fixture
async def mine():
    """The default workspace, with follow-up on until the test ends."""
    async with system_session() as session:
        agent = Agent(workspace_id=DEFAULT_WORKSPACE_ID, name="Asha", config={"name": "Asha"})
        session.add(agent)

    class Mine:
        workspace_id, agent_id = DEFAULT_WORKSPACE_ID, agent.id

        def scope(self):
            return with_scope(DEFAULT_WORKSPACE_ID)

    await switch(Mine(), enabled=True)
    yield Mine()
    async with system_session() as session:
        for row in (await session.execute(select(LeadPolicy))).scalars():
            if row.workspace_id == DEFAULT_WORKSPACE_ID:
                await session.delete(row)


def a_phone() -> str:
    return f"+919{random.randrange(10**9):09d}"


async def test_pause_resume_and_lost(client, mine):
    now = system_clock.now()
    lead = await review(mine, await make_lead(mine, phone=a_phone(), at=now), now=now)
    url = f"{API}/{lead.id}"
    shown = (await client.get(url)).json()
    assert shown["followup_enabled"] and not shown["do_not_call"]
    assert (shown["followup"]["rule"], shown["followup"]["status"]) == ("hot_recall", "scheduled")

    paused = (await client.patch(url, json={"followup_state": "paused"})).json()
    assert (paused["followup_state"], paused["next_followup_at"]) == ("paused", None)
    assert await statuses(lead.id) == ["cancelled"]
    resumed = (await client.patch(url, json={"followup_state": "active"})).json()
    assert resumed["next_followup_at"] and await statuses(lead.id) == ["cancelled", "scheduled"]
    lost = (await client.post(f"{url}/mark-lost", json={})).json()
    assert lost["followup_state"] == "stopped" and await statuses(lead.id) == ["cancelled"] * 2


async def test_do_not_call_on_the_contact_stops_the_lead_and_refuses_resume(client, mine):
    now = system_clock.now()
    lead = await review(mine, await make_lead(mine, phone=a_phone(), at=now), now=now)
    contact = f"/api/v1/contacts/{lead.contact_id}"
    assert (await client.patch(contact, json={"do_not_call": True})).status_code == 200
    shown = (await client.get(f"{API}/{lead.id}")).json()
    assert (shown["score"], shown["temperature"], shown["followup_state"]) == (0, "cold", "stopped")
    assert shown["do_not_call"] and shown["breakdown"]["next"] == "do_not_call"
    assert await statuses(lead.id) == ["cancelled"]
    for method, path, body in (
        ("PATCH", "", {"followup_state": "active"}), ("POST", "/call-now", {}),
        ("POST", "/schedule", {"at": (now + timedelta(days=1)).isoformat()}),
    ):
        assert (await client.request(method, f"{API}/{lead.id}{path}", json=body)).status_code == 409, path

    await client.patch(contact, json={"do_not_call": False})
    assert (await client.get(f"{API}/{lead.id}")).json()["score"] == 70
    assert await statuses(lead.id) == ["cancelled"], "allowed again is not asked to be called"


async def test_a_number_on_the_list_stops_its_lead(client, mine):
    phone, now = a_phone(), system_clock.now()
    lead = await review(mine, await make_lead(mine, phone=phone, at=now), now=now)
    entry = (await client.post("/api/v1/compliance/dnc", json={"phone": phone})).json()
    assert ((await the_lead(lead.id)).score, await statuses(lead.id)) == (0, ["cancelled"])
    assert (await client.delete(f"/api/v1/compliance/dnc/{entry['id']}")).status_code == 204
    assert (await the_lead(lead.id)).score == 70


async def test_the_owner_plans_a_call_instead(client, mine):
    now = system_clock.now()
    lead = await review(mine, await make_lead(mine, phone=a_phone(), at=now), now=now)
    at = (now + timedelta(days=1)).isoformat()
    made = await client.post(f"{API}/{lead.id}/schedule", json={"at": at, "note": "Offer the July price."})
    assert made.status_code == 201, made.text
    again = await client.post(f"{API}/{lead.id}/schedule", json={"at": at})
    assert (again.status_code, again.json()["id"]) == (200, made.json()["id"])
    briefs = await rows(CallBrief, lead.id)
    assert [(b.created_by, b.status) for b in briefs] == [(followup.ENGINE, "cancelled"), ("user", "scheduled")]
    assert briefs[1].spec["objective"] == "Offer the July price."
    await review(mine, lead.id, now=now)
    assert len(await rows(CallBrief, lead.id)) == 2, "one planned call is enough"
    assert (await client.post(f"{API}/{lead.id}/schedule", json={"at": "2020-01-01T10:00:00Z"})).status_code == 200


async def test_call_now_asks_the_gate(client, mine, monkeypatch):
    monkeypatch.setattr(get_settings(), "calling_window", "00:00-23:59:59.999999")  # tests also run at night
    async with system_session() as session:  # other tests may have approved it
        workspace = await session.get(Workspace, mine.workspace_id)
        before, workspace.trust_level = workspace.trust_level, "sandbox"
    lead_id = await make_lead(mine, phone=a_phone(), at=system_clock.now())
    with fake_telephony() as fake:
        answer = await client.post(f"{API}/{lead_id}/call-now")
        async with system_session() as session:
            (await session.get(Workspace, mine.workspace_id)).trust_level = before
        assert answer.status_code == 201, answer.text
        assert answer.json()["status"] == "failed" and answer.json()["failure_reason"]
        assert not fake.sip_requests  # the default workspace is not approved to call anybody


# -- who must not be rung -----------------------------------------------------


async def a_brief(where, phone: str, **values) -> str:
    async with system_session() as session:
        brief = CallBrief(
            workspace_id=where.workspace_id, agent_id=where.agent_id, target_phone=phone, tz="Asia/Kolkata",
            run_at=NOW, next_attempt_at=NOW, spec={},
            **({"kind": "followup", "status": "scheduled", "requested_purpose": "service"} | values),
        )
        session.add(brief)
    return brief.id


async def the_brief(brief_id: str) -> CallBrief:
    async with system_session() as session:
        return await session.get(CallBrief, brief_id)


async def test_deleting_a_contact_cancels_every_call_to_them(client, mine):
    phone, now = a_phone(), system_clock.now()
    lead = await review(mine, await make_lead(mine, phone=phone, at=now), now=now)
    (recall,) = await rows(CallBrief, lead.id)
    by_id = await a_brief(mine, a_phone(), contact_id=lead.contact_id)
    by_number = await a_brief(mine, phone)
    ringing = await a_brief(mine, phone, status="dialing")
    series = await a_brief(mine, phone, is_series=True, recurrence="FREQ=DAILY")
    talking = await a_brief(mine, phone, status="in_progress", retry_max=2)
    others = [
        await a_brief(mine, a_phone()), await a_brief(mine, phone, kind="wakeup", requested_purpose="personal_self")
    ]
    assert (await client.delete(f"/api/v1/contacts/{lead.contact_id}")).status_code == 204
    for brief_id in (recall.id, by_id, by_number, ringing, series):
        assert (await the_brief(brief_id)).status == "cancelled"
    brief = await the_brief(talking)
    assert (brief.status, brief.retry_max) == ("in_progress", 0), "no second call after this one"
    assert [(await the_brief(x)).status for x in others] == ["scheduled"] * 2
    assert await the_lead(lead.id) is None


async def test_a_contact_deleted_while_its_recall_is_planned_leaves_none(client, mine):
    for _ in range(5):
        phone, now = a_phone(), system_clock.now()
        lead_id = await make_lead(mine, phone=phone, at=now)
        contact_id = (await the_lead(lead_id)).contact_id
        _, answer = await asyncio.gather(
            review(mine, lead_id, now=now), client.delete(f"/api/v1/contacts/{contact_id}")
        )
        assert answer.status_code == 204
        async with system_session() as session:
            found = await session.execute(select(CallBrief.status).where(CallBrief.target_phone == phone))
            assert set(found.scalars()) <= {"cancelled"}


async def test_the_stage_and_the_flag_are_one(client, mine):
    now = system_clock.now()
    lead = await review(mine, await make_lead(mine, phone=a_phone(), at=now), now=now)
    url = f"/api/v1/contacts/{lead.contact_id}"

    async def change(**body) -> tuple:
        answer = await client.patch(url, json=body)
        shown = answer.json()
        return answer.status_code, shown.get("stage"), shown.get("do_not_call")

    assert await change(stage="do_not_call") == (200, "do_not_call", True)
    assert await statuses(lead.id) == ["cancelled"] and (await the_lead(lead.id)).followup_state == "stopped"
    assert (await change(stage="qualified", name="Other"))[0] == 409
    assert (await client.get(url)).json()["name"] == "Meera", "nothing of a refused change is kept"
    assert (await change(stage="do_not_call", do_not_call=False))[0] == 400
    assert await change(do_not_call=False) == (200, "new", False)
    assert await change(do_not_call=True) == (200, "do_not_call", True)
    assert await change(do_not_call=False, stage="qualified") == (200, "qualified", False)
    assert (await change(stage="DO_NOT_CALL"))[0] == 422


def test_no_call_outcome_takes_do_not_call_back():
    from control_plane.services.contacts import _advance_stage

    contact = Contact(phone_number="+919800000000", stage="new")
    contact.set_do_not_call(True)
    for outcome in ("not_interested", "goal_achieved"):
        _advance_stage(contact, Call(outcome=outcome))
        assert (contact.stage, contact.do_not_call) == ("do_not_call", True)


async def test_an_action_after_a_call_sets_both(world):
    from control_plane.briefs.on_complete import run_on_complete_job

    phone = number()
    lead = await review(world, await make_lead(world, phone=phone))
    brief_id = await a_brief(world, phone, contact_id=lead.contact_id, status="done")
    async with system_session() as session:
        (await session.get(CallBrief, brief_id)).spec = {
            "kind": "followup", "target": {"phone": phone}, "agent_id": world.agent_id, "objective": "Ask.",
            "schedule": {"timezone": "Asia/Kolkata"},
            "on_complete": [{"type": "update_crm", "stage": "do_not_call"}],
        }
    with world.scope():
        await run_on_complete_job(
            ClaimedJob(1, "", {"brief_id": brief_id, "index": 0}, world.workspace_id, 1, 3, "o")
        )
    async with system_session() as session:
        contact = await session.get(Contact, lead.contact_id)
    assert contact.do_not_call and (await the_lead(lead.id)).followup_state == "stopped"
    assert (await rows(CallBrief, lead.id))[0].status == "cancelled"


async def test_switched_off_while_a_recall_is_planned(world):
    """Either the rule sees that it is off, or switching off finds the recall."""
    lead_id = await make_lead(world)
    with world.scope():
        async with session_scope() as planning:
            lead = await service.lock(planning, lead_id)
            await followup.review(planning, lead, now=NOW, fresh=True)
            off = asyncio.create_task(switch(world, enabled=False))
            await asyncio.sleep(0.3)
            assert not off.done(), "it waits for the recall that is being planned"
        await off
        await followup.switched_off(now=NOW)
    assert await statuses(lead_id) == ["cancelled"]


@pytest.mark.parametrize("change", ["off", "contact", "stage"])
async def test_what_changes_just_before_the_recall_is_planned_counts(world, monkeypatch, change):
    lead_id = await make_lead(world)
    looked = followup._planned_by_the_owner

    async def then_it_changes(session, lead):
        found = await looked(session, lead)
        if change == "off":
            await switch(world, enabled=False)
        elif change == "stage":
            lead.stage = "lost"
        else:
            async with system_session() as other:
                other.add(DncEntry(workspace_id=world.workspace_id, phone=phone, source="manual"))
        return found

    async with system_session() as session:
        phone = (await session.get(Contact, (await the_lead(lead_id)).contact_id)).phone_number
    monkeypatch.setattr(followup, "_planned_by_the_owner", then_it_changes)
    await review(world, lead_id)
    assert await rows(CallBrief, lead_id) == []


@pytest.mark.parametrize(
    ("change", "reason"),
    [("nothing", None), ("off", "FOLLOWUP_OFF"), ("paused", "FOLLOWUP_STOPPED"), ("lost", "FOLLOWUP_STOPPED"),
     ("contact", "ON_DNC"), ("platform", "ON_DNC"), ("superseded", "FOLLOWUP_SUPERSEDED")],
)
async def test_a_recall_is_checked_again_as_it_is_dialled(world, change, reason):
    """The rows change behind the engine's back, as when its own clean-up is late."""
    lead = await review(world, await make_lead(world))
    (brief,) = await rows(CallBrief, lead.id)
    if change == "off":
        await switch(world, enabled=False)
    async with system_session() as session:
        row = await session.get(Lead, lead.id)
        contact = await session.get(Contact, lead.contact_id)
        if change == "paused":
            row.followup_state = "paused"
        elif change == "lost":
            row.stage = "lost"
        elif change == "contact":
            contact.set_do_not_call(True)
        elif change == "platform":
            session.add(PlatformDnc(phone=contact.phone_number, source="opt_out_confirmed"))
        elif change == "superseded":
            run = (await session.execute(select(FollowUpRun).where(FollowUpRun.lead_id == lead.id))).scalar_one()
            run.status = "superseded"
    with fake_telephony(clock=FakeClock(NOW)) as fake:
        await Dialer(clock=FakeClock(brief.next_attempt_at)).drain()
        assert bool(fake.sip_requests) is (reason is None)
    if reason:
        brief = await the_brief(brief.id)
        assert (brief.status, brief.failure_reason) == ("cancelled", reason)


# -- the owner's calls, when the lead changes ---------------------------------


async def plan(where, lead_id: str, *, now=NOW, after=timedelta(days=1)) -> str:
    with where.scope():
        async with session_scope() as session:
            brief, created = await followup.call_lead(session, lead_id, at=now + after, note="", now=now)
        await followup.sweep(lead_id, now=now)
    assert created
    return brief.id


async def notices(where) -> list[dict]:
    async with system_session() as session:
        found = await session.execute(
            select(Event).where(Event.workspace_id == where.workspace_id, Event.type == "notification.created")
            .order_by(Event.id)
        )
        return [event.payload for event in found.scalars()]


async def talked(world, lead_id: str, signals: dict | None, *, at=None, **fields) -> str:
    """A call with the lead that is over. ``signals`` None: not analysed yet."""
    lead = await the_lead(lead_id)
    async with system_session() as session:
        contact = await session.get(Contact, lead.contact_id)
        call = Call(
            workspace_id=world.workspace_id, agent_id=world.agent_id, contact_id=contact.id,
            phone_number=contact.phone_number, **({
                "direction": "inbound", "status": "completed", "ended_at": at or NOW, "analysis_rev": 1,
                "analysis_status": "pending", "outcome": "partial", "final_source": "worker",
            } | fields),
        )
        session.add(call)
    if signals is not None:
        await analysed(world, call.id, signals)
    return call.id


async def analysed(world, call_id: str, signals: dict) -> None:
    async with system_session() as session:
        call = await session.get(Call, call_id)
        call.analysis_status, call.call_metadata = "done", {SIGNALS_KEY: signals}
    with world.scope():
        await feature.run_rescore(ClaimedJob(1, "", {"call_id": call_id}, world.workspace_id, 1, 3, "o"))


@pytest.mark.parametrize("change", ["not_interested", "booked"])
async def test_a_conversation_takes_back_the_call_the_owner_planned(world, change):
    lead_id = await make_lead(world)
    planned = await plan(world, lead_id)
    await talked(world, lead_id, HOT | {change: True})
    await review(world, lead_id)
    await review(world, lead_id)
    brief = await the_brief(planned)
    assert (brief.status, brief.failure_reason) == ("cancelled", "LEAD_CHANGED")
    (notice,) = await notices(world)
    assert "Meera" in notice["title"] + notice["body"]

    # The owner knows now, and still wants to call.
    later = await plan(world, lead_id)
    await review(world, lead_id)
    with world.scope():
        async with session_scope() as session:
            await service.rescore(
                session, await service.lock(session, lead_id), (await service.get_policy(session)).scoring
            )
    await review(world, lead_id)
    assert (await the_brief(later)).status == "scheduled"
    await talked(world, lead_id, HOT | {change: True})
    await review(world, lead_id)
    assert (await the_brief(later)).status == "cancelled", "they said it again"
    assert len(await notices(world)) == 2


@pytest.mark.parametrize("change", ["lost", "won", "booked", "paused"])
async def test_the_owner_changes_the_lead_and_the_planned_call_goes(client, mine, change):
    now = system_clock.now()
    lead_id = await make_lead(mine, phone=a_phone(), at=now)
    planned, told = await plan(mine, lead_id, now=now), len(await notices(mine))
    if change == "lost":
        answer = await client.post(f"{API}/{lead_id}/mark-lost", json={})
    else:
        body = {"followup_state": "paused"} if change == "paused" else {"stage": change}
        answer = await client.patch(f"{API}/{lead_id}", json=body)
    assert answer.status_code == 200
    assert (await the_brief(planned)).status == "cancelled" and len(await notices(mine)) == told + 1
    later = await plan(mine, lead_id, now=now)
    await client.patch(f"{API}/{lead_id}", json={"notes": "Wants a call.", "tags": ["x"]})
    await review(mine, lead_id, now=now)
    assert (await the_brief(later)).status == "scheduled"


async def test_the_owners_call_is_not_dialled_after_a_change_nobody_acted_on(world):
    lead_id = await make_lead(world)
    planned = await plan(world, lead_id)
    await talked(world, lead_id, HOT | {"not_interested": True})  # scored; followup.evaluate did not run
    with fake_telephony(clock=FakeClock(NOW)) as fake:
        await Dialer(clock=FakeClock(NOW + timedelta(days=1))).drain()
        assert not fake.sip_requests
    assert (await the_brief(planned)).status == "cancelled" and len(await notices(world)) == 1


# -- as a recall is dialled ---------------------------------------------------


async def dial(at) -> int:
    with fake_telephony(clock=FakeClock(at)) as fake:
        fake.default = Dial(Outcome.NO_ANSWER, ring_s=0)
        await Dialer(clock=FakeClock(at)).drain()
        return len(fake.sip_requests)


@pytest.mark.parametrize("signals", [HOT, HOT | {"not_interested": True}])
@pytest.mark.parametrize("by", ["engine", "owner"])
async def test_a_recall_waits_for_what_the_last_call_said(world, by, signals):
    lead_id = await make_lead(world)
    if by == "engine":
        due = (await review(world, lead_id)).next_followup_at
    else:
        await plan(world, lead_id)
        due = NOW + timedelta(days=1)
    (brief,) = await rows(CallBrief, lead_id)
    call_id = await talked(world, lead_id, None, at=due - timedelta(minutes=1))
    assert await dial(due) == 0
    brief = await the_brief(brief.id)
    assert brief.status == "scheduled" and due < brief.next_attempt_at <= due + timedelta(minutes=2)
    # Analysed, but not scored yet.
    async with system_session() as session:
        (await session.get(Call, call_id)).analysis_status = "done"
    assert await dial(brief.next_attempt_at) == 0
    await analysed(world, call_id, signals)
    brief = await the_brief(brief.id)
    assert await dial(brief.next_attempt_at) == (0 if signals.get("not_interested") else 1)


async def test_an_analysis_that_never_comes_does_not_hold_a_recall_for_ever(world):
    lead_id = await make_lead(world)
    due = (await review(world, lead_id)).next_followup_at
    await talked(world, lead_id, None, at=due - timedelta(hours=3))
    assert await dial(due) == 1


async def test_a_recall_counts_from_the_moment_it_is_dialled(world):
    """The rule drops it between the claim and the clean-up: the phone rang all the same."""
    lead = await review(world, await make_lead(world))
    (brief,) = await rows(CallBrief, lead.id)
    with world.scope():
        with fake_telephony(clock=FakeClock(NOW)):
            claim = await dialer.claim_brief(brief.id, clock=FakeClock(brief.next_attempt_at))
        assert claim.status == "dialing"
        assert (await the_lead(lead.id)).auto_recalls_total == 1
        async with session_scope() as session:
            row = await service.lock(session, lead.id)
            service.stop_followups(row)
            await followup.review(session, row, now=NOW)
    lead = await the_lead(lead.id)
    (run,) = await rows(FollowUpRun, lead.id)
    assert (run.status, lead.auto_recalls_total) == ("done", 1)


@pytest.mark.parametrize("cap", ["total", "rule"])
async def test_the_limits_are_checked_again_as_it_is_dialled(world, cap):
    lead = await review(world, await make_lead(world))
    if cap == "total":
        async with system_session() as session:
            (await session.get(Lead, lead.id)).auto_recalls_total = 4
    else:
        await switch(world, enabled=True, hot_recall_max=0)
    (brief,) = await rows(CallBrief, lead.id)
    assert await dial(brief.next_attempt_at) == 0
    brief = await the_brief(brief.id)
    assert (brief.status, brief.failure_reason) == ("cancelled", "FOLLOWUP_CAP")


async def test_a_lead_that_is_being_changed_is_not_dialled_meanwhile(world):
    lead = await review(world, await make_lead(world))
    (brief,) = await rows(CallBrief, lead.id)
    with world.scope():
        async with session_scope() as session:
            await service.lock(session, lead.id)
            claim = await asyncio.wait_for(
                dialer.claim_brief(brief.id, clock=FakeClock(brief.next_attempt_at)), timeout=5
            )
            assert claim.status == "deferred"
    assert await dial((await the_brief(brief.id)).next_attempt_at) == 1


async def test_who_rejects_a_recall_gets_no_second_one_that_day(world):
    await switch(world, enabled=True, hot_recall_after_h=1)
    lead = await review(world, await make_lead(world))
    with fake_telephony(clock=FakeClock(NOW)) as fake:
        lead = await ring(world, lead.id, fake, Outcome.REJECTED)
    tz = ZoneInfo("Asia/Kolkata")
    assert lead.next_followup_at.astimezone(tz).date() == NOW.astimezone(tz).date() + timedelta(days=1)


async def test_a_recall_that_waits_moves_to_the_day_after_a_rejection(world):
    lead = await review(world, await make_lead(world))
    (brief,) = await rows(CallBrief, lead.id)
    await talked(
        world, lead.id, None, at=brief.next_attempt_at - timedelta(hours=1), direction="outbound",
        status="declined", sip_status_code=603, analysis_status="skipped", analysis_rev=0,
    )
    assert await dial(brief.next_attempt_at) == 0
    moved = (await the_brief(brief.id)).next_attempt_at.astimezone(ZoneInfo("Asia/Kolkata"))
    assert (moved.date(), moved.hour) == (NOW.date() + timedelta(days=1), 9)
    assert await dial(moved) == 1


async def test_an_opt_out_by_key_stops_the_lead_everywhere(world):
    phone, other = number(), await make_world()
    lead = await review(world, await make_lead(world, phone=phone))
    async with system_session() as session:
        call = Call(workspace_id=other.workspace_id, direction="outbound", phone_number=phone, status="in_progress")
        session.add(call)
    with other.scope():
        await suppression.opt_out_by_key(call.id, key="9", now=NOW)
    lead = await the_lead(lead.id)
    assert (lead.score, lead.followup_state) == (0, "stopped") and await statuses(lead.id) == ["cancelled"]
