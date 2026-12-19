"""Calling leads again (§11.2 B4): the rules and their limits, the owner's changes, do-not-call."""

from __future__ import annotations

import asyncio
import random
from datetime import timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from control_plane.compliance import gate, suppression
from control_plane.db.models import (
    DEFAULT_WORKSPACE_ID,
    Agent,
    Call,
    CallBrief,
    Contact,
    DncEntry,
    FollowUpRun,
    Lead,
    LeadPolicy,
    PlatformDnc,
)
from control_plane.db.session import session_scope
from control_plane.jobs import ClaimedJob
from control_plane.leads import feature, followup, followup_feature, service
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
    lead_id = await make_lead(mine, phone=a_phone(), at=system_clock.now())
    with fake_telephony() as fake:
        answer = await client.post(f"{API}/{lead_id}/call-now")
        assert answer.status_code == 201, answer.text
        assert answer.json()["status"] == "failed" and answer.json()["failure_reason"]
        assert not fake.sip_requests  # the default workspace is not approved to call anybody
