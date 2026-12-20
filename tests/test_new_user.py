"""The first hour of somebody who has just signed up, with the limits a server really has.

Nobody has approved their workspace, and it has no number of its own. Everything with
their own phone works all the same; only calls to other people wait for the approval.
The real gate, dialer, worker and routes; only LiveKit, the voice and the model are fake.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from control_plane.api import deps
from control_plane.auth.stub import StubAuthProvider
from control_plane.briefs import lifecycle
from control_plane.compliance.gate import ReasonCode
from control_plane.compliance.words import OTHER, why_not
from control_plane.db.models import Call, Event
from control_plane.db.session import session_scope
from control_plane.notify.notices import notice_for
from control_plane.scheduler.dialer import Dialer, finish_dials
from control_plane.sim import fake_telephony
from control_plane.tenancy import with_scope
from core.config.settings import Settings, get_settings
from core.utils.clock import FakeClock
from tests.calls import park_other_dials
from tests.compliance_world import clean_slate, number
from tests.connector_kit import API, http_client
from tests.db import system_session
from tests.gate import SHARED_DID, dnd_list_exists, providers_ready
from tests.test_inbound_routing import did, enter, ring
from tests.verification_kit import Handset

P = f"{API}/personal"
PIN = "482915"


@pytest.fixture(autouse=True)
async def _ready(monkeypatch):
    await clean_slate()
    await park_other_dials()
    await dnd_list_exists()
    await providers_ready()
    settings = get_settings()
    for name in (
        "pool_self_usd", "pool_sandbox_usd", "pool_approved_usd", "pool_platform_usd", "lifetime_cap_usd",
        "global_daily_calls", "global_hourly_spike_usd", "self_daily_calls", "self_daily_minutes", "self_daily_usd",
        "sandbox_daily_usd", "web_daily_calls", "max_call_seconds", "max_concurrent_calls", "transfers_enabled",
    ):
        monkeypatch.setattr(settings, name, Settings.model_fields[name].default)
    monkeypatch.setattr(settings, "shared_did", SHARED_DID)
    # The path must not depend on the hour at which the tests run.
    monkeypatch.setattr(settings, "calling_window", "00:00-23:59:59.999999")
    signup = settings.model_copy(update={"auth_provider": "stub", "auto_provision_workspace": True, "signup_open": True})
    monkeypatch.setattr(deps, "get_settings", lambda: signup)
    monkeypatch.setattr(deps, "get_auth_provider", StubAuthProvider)


async def call_where(*where) -> Call:
    async with system_session() as session:
        return (await session.execute(select(Call).where(*where))).scalar_one()


async def talked(call: Call, seconds: float) -> None:
    """The worker reports the end of a dialled call."""
    now = datetime.now(UTC)
    with with_scope(call.workspace_id):
        async with session_scope() as session:
            await lifecycle.finalise(
                session, call.id, status="completed", ended_reason="caller_hung_up",
                answered_at=now - timedelta(seconds=seconds), ended_at=now, now=now, metrics={"duration_s": seconds},
            )


async def test_a_new_user_from_sign_in_to_their_assistant(monkeypatch, tmp_path):
    phone, handset = number(), Handset(monkeypatch, tmp_path)
    token = json.dumps({"sub": f"user_{uuid.uuid4().hex}", "email": "asha@example.com", "name": "Asha"})
    headers = {"Authorization": f"Bearer {token}", "X-Timezone": "Asia/Kolkata"}
    async with http_client(headers=headers) as client:
        me = (await client.get(f"{API}/me")).json()
        workspace_id = me["workspace"]["id"]
        assert me["personal_agent_id"] and me["workspace"]["trust_level"] == "sandbox"

        # Their phone.
        added = await client.post(f"{P}/phones", json={"phone": phone})
        assert added.status_code == 201, added.text
        url = f"{P}/phones/{added.json()['id']}"
        with fake_telephony(worker=handset) as fake:
            asked = await client.post(f"{url}/verify")
            assert asked.status_code == 202, asked.text
            await finish_dials()
            await handset.finished(fake)
        confirmed = await client.post(f"{url}/confirm", json={"code": handset.mouth.codes[0]})
        assert (confirmed.status_code, confirmed.json()["status"]) == (200, "verified")

        assert (await client.put(f"{P}/pin", json={"pin": PIN})).status_code == 204

        # An agent, and a call from it to their own phone.
        defaults = (await client.get(f"{API}/meta/defaults")).json()
        agent = await client.post(f"{API}/agents", json={"name": "Asha Dental", "config": defaults | {"name": "Asha Dental"}})
        assert agent.status_code == 201, agent.text
        agent_id = agent.json()["id"]
        assert agent.json()["ready"]
        with fake_telephony() as fake:
            demo = await client.post(f"{API}/calls", json={"agent_id": agent_id, "phone_number": phone})
            assert demo.status_code == 201, demo.text
            await finish_dials()
            await Dialer().drain()
            assert fake.sip_requests == [phone]
        call = await call_where(Call.id == demo.json()["id"])
        assert call.error is None and call.call_metadata["plan"]["purpose"] == "personal_self"
        await talked(call, 60)

        # A reminder.
        at = datetime.now(UTC) + timedelta(minutes=30)
        reminder = await client.post(f"{P}/reminders", json={"text": "Take the medicine", "run_at": at.isoformat()})
        assert reminder.status_code == 201, reminder.text
        with fake_telephony() as fake:
            await Dialer(clock=FakeClock(at + timedelta(seconds=5))).drain()
            assert fake.sip_requests == [phone]
        await talked(await call_where(Call.brief_id == reminder.json()["id"]), 30)

        # "Call me", and then they ring it themselves.
        with fake_telephony() as fake:
            assert (await client.post(f"{P}/call-me")).status_code == 201
            await finish_dials()
            assert fake.sip_requests == [phone]
        await talked(await call_where(Call.workspace_id == workspace_id, Call.ended_at.is_(None)), 30)
        ringing = await ring(client, await did(), f"0{phone[3:]}")
        opened = await enter(client, ringing, PIN)
        assert opened["ok"] and opened["plan"]["agent_config"]["goal"], opened

        # Somebody else's phone is the one thing that waits, and it says what for.
        with fake_telephony() as fake:
            other = await client.post(f"{API}/calls", json={"agent_id": agent_id, "phone_number": number()})
            assert other.status_code == 201
            await finish_dials()
            await Dialer().drain()
            assert fake.sip_requests == []
        refused = (await client.get(f"{API}/calls/{other.json()['id']}")).json()
        assert refused["status"] == "failed"
        assert "approved" in refused["error"] and "NOT_APPROVED" not in refused["error"]


def test_a_reminder_that_was_refused_says_why_in_words():
    notice = notice_for(Event(type="brief.failed", payload={"kind": "reminder", "failure_reason": "USER_CAP_USD"}))
    assert "spending limit for today is reached" in notice.body and "cap" not in notice.body.lower()


def test_every_refusal_of_the_gate_has_words():
    never_here = {"VERIFY_CAP", "TRANSFER_DESTINATION_NOT_ALLOWED", "TRANSFERS_OFF", "HELPLINE_CAP", "TRANSFER_FAILED", "GATE_ERROR"}
    assert {code for code in ReasonCode if why_not((code,)) == OTHER} == never_here
