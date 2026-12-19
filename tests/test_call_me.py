"""``POST /personal/call-me``: the user's own phone, through the real gate and scheduler."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from control_plane.db.models import BriefAttempt, CallBrief, SystemFlag, UserPhone, UserProfile
from control_plane.scheduler.dialer import finish_dials
from control_plane.sim import Outcome, fake_telephony
from tests.calls import park_other_dials
from tests.compliance_world import clean_slate, make_world, number, roomy
from tests.connector_kit import API, Person, http_client, signed_in
from tests.db import system_session
from tests.gate import dnd_list_exists

URL = f"{API}/personal/call-me"


@pytest.fixture(autouse=True)
async def _ready(monkeypatch):
    await clean_slate()
    await park_other_dials()
    await dnd_list_exists()
    roomy(monkeypatch)


@pytest.fixture
async def world():
    world = await make_world(trust="sandbox", did=False)
    async with system_session() as session:
        session.add(UserProfile(user_id=world.user_id, workspace_id=world.workspace_id, personal_agent_id=world.agent_id))
    return world


@pytest.fixture
async def client(world):
    with signed_in(Person(world.user_id, world.workspace_id)):
        async with http_client() as http:
            yield http


async def verified_phone(world, *, cooling: bool = False, proven: bool = True) -> UserPhone:
    now = datetime.now(UTC)
    phone = UserPhone(
        workspace_id=world.workspace_id, user_id=world.user_id, e164=number(),
        verified_at=now if proven else None, pending_claim_until=now + timedelta(hours=70) if cooling else None,
    )
    async with system_session() as session:
        session.add(phone)
    return phone


async def briefs(world) -> list[CallBrief]:
    async with system_session() as session:
        rows = await session.execute(select(CallBrief).where(CallBrief.workspace_id == world.workspace_id))
        return list(rows.scalars())


async def test_the_assistant_rings_the_users_own_phone_once(client, world):
    with fake_telephony() as fake:
        first = await client.post(URL)
        assert first.status_code == 201, first.text
        second = await client.post(URL, json={})
        assert (second.status_code, second.json()["id"]) == (200, first.json()["id"])
        await finish_dials()
        assert fake.sip_requests == [world.own_phone]
    (brief,) = await briefs(world)
    assert (brief.target_phone, brief.requested_purpose, brief.user_id) == (world.own_phone, "personal_self", world.user_id)
    async with system_session() as session:
        attempt = (await session.execute(select(BriefAttempt).where(BriefAttempt.brief_id == brief.id))).scalar_one()
    assert attempt.effective_purpose == "personal_self" and attempt.audit_id, "the gate decided"


async def test_another_verified_phone_can_be_chosen(client, world):
    other = await verified_phone(world)
    with fake_telephony() as fake:
        assert (await client.post(URL, json={"phone_id": other.id})).status_code == 201
        await finish_dials()
        assert fake.sip_requests == [other.e164]


async def test_it_is_not_a_way_to_call_anybody_else(client, world):
    stranger = await make_world(trust="sandbox", did=False)
    theirs = await verified_phone(stranger)
    unproven, cooling = await verified_phone(world, proven=False), await verified_phone(world, cooling=True)
    with fake_telephony() as fake:
        for phone_id in (theirs.id, unproven.id, cooling.id, "nonsense"):
            assert (await client.post(URL, json={"phone_id": phone_id})).status_code == 404
        assert (await client.post(URL, json={"phone": theirs.e164})).status_code == 422
        async with system_session() as session:
            for row in (await session.execute(select(UserPhone).where(UserPhone.user_id == world.user_id))).scalars():
                await session.delete(row)
        refused = await client.post(URL)
        assert refused.status_code == 409 and "verify" in refused.json()["detail"]
        await finish_dials()
        assert fake.sip_requests == [] and await briefs(world) == []


async def test_without_an_assistant_there_is_nobody_to_call(client, world):
    async with system_session() as session:
        (await session.get(UserProfile, world.user_id)).personal_agent_id = None
    assert (await client.post(URL)).status_code == 409 and await briefs(world) == []


async def test_the_kill_switch_stops_it(client, world):
    async with system_session() as session:
        session.add(SystemFlag(key="dialing_paused", value=True))
    with fake_telephony() as fake:
        await client.post(URL)
        await finish_dials()
        assert fake.sip_requests == []


async def test_when_it_is_over_the_next_click_calls_again(client, world):
    with fake_telephony(default=Outcome.BUSY) as fake:
        first = (await client.post(URL)).json()
        await finish_dials()
        (brief,) = await briefs(world)
        assert brief.status == "failed", "nobody asked it to try again by itself"
        second = await client.post(URL)
        assert second.status_code == 201 and second.json()["id"] != first["id"]
        await finish_dials()
        assert len(fake.sip_requests) == 2
