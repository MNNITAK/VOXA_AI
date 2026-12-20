"""What has to hold across features: one limit on rings per person, and no card number or
code on any page, whichever feature called or shows it."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from control_plane.briefs import analysis, lifecycle
from control_plane.compliance.gate import ReasonCode as R
from control_plane.connectors import accounts
from control_plane.connectors.adapters.voxa_business import TITLE
from control_plane.db.models import Call, Contact, Event, Lead, Task, ToolAudit
from control_plane.db.session import session_scope
from control_plane.jobs import ClaimedJob
from control_plane.leads import feature, followup
from control_plane.leads.calls import SIGNALS_KEY
from control_plane.sim import Outcome, fake_telephony
from core.config.settings import get_settings
from tests.compliance_world import NOW, make_world, number
from tests.connector_kit import http_client, new_call, run, scoped
from tests.db import system_session
from tests.test_business import NOW as TODAY
from tests.test_business import clock, get, owner  # noqa: F401
from tests.test_followup import _ready, make_lead, review, ring, switch  # noqa: F401

CARD, OTP = "4111 1111 1111 1111", "452189"
KINDS = ("recall", "scheduled_intent", "wakeup", "reminder", "followup")


@pytest.mark.parametrize("cap,code", [("freq_cap_24h", R.FREQ_CAP_24H), ("freq_cap_7d", R.FREQ_CAP_7D)])
async def test_every_kind_of_call_counts_towards_one_limit_per_person(monkeypatch, cap, code):
    mine, other = await make_world(), await make_world()
    monkeypatch.setattr(get_settings(), cap, 3)
    await switch(mine, enabled=True)
    phone = number()
    lead_id = await make_lead(mine, phone=phone)
    await review(mine, lead_id)
    with fake_telephony() as fake:
        await ring(mine, lead_id, fake, Outcome.NO_ANSWER)  # a real follow-up, through the dialer
        assert len(fake.sip_requests) == 1
    now = NOW + timedelta(hours=8)

    for world, kind in ((mine, "scheduled_intent"), (other, "wakeup")):
        assert (await world.ask(phone, kind=kind, state="ended", now=now)).verdict == "allow"
    for world in (mine, other):
        for kind in KINDS:
            refused = await world.ask(phone, kind=kind, now=now)
            assert refused.verdict == "defer" and code in refused.reasons, kind
    assert (await mine.ask(number(), kind="recall", now=now)).verdict == "allow"


async def test_the_owners_own_phone_has_one_limit_for_every_kind(monkeypatch):
    world = await make_world()
    monkeypatch.setattr(get_settings(), "self_phone_daily_calls", 3)
    for kind in ("wakeup", "scheduled_intent", "recall"):
        allowed = await world.ask(world.own_phone, kind=kind, state="ended", max_duration_s=60)
        assert allowed.verdict == "allow", allowed.reasons
    for kind in KINDS:
        assert R.SELF_CAP in (await world.ask(world.own_phone, kind=kind)).reasons, kind


async def test_no_page_summary_or_follow_up_shows_a_card_number(owner, monkeypatch):  # noqa: F811
    person = owner.person
    call_id, headers = await new_call(person, principal="third_party", direction="inbound")
    async with system_session() as session:
        contact = Contact(workspace_id=person.workspace_id, phone_number=f"+{919_100_000_000 + id(person) % 10**8}")
        session.add(contact)
        await session.flush()
        (await session.get(Call, call_id)).contact_id = contact.id

    with scoped(person):
        async with session_scope() as session:
            await accounts.ensure_internal(session, user_id=person.user_id)
    async with http_client() as client:
        done = await run(
            client, (call_id, headers), "callback.request", {"question": f"Can I pay with {CARD}, OTP {OTP}?"}
        )
        assert done["status"] == "ok", done
    with scoped(person):
        async with session_scope() as session:
            await lifecycle.finalise(
                session, call_id, status="completed", now=TODAY, outcome="unknown",
                transcript=[{"speaker": "user", "text": f"My card is {CARD} and the OTP is {OTP}"}],
            )
        async with session_scope() as session:
            call = (await session.execute(select(Call).where(Call.id == call_id))).scalar_one()
        signals = {"intent": 1, "timeline": 1, "budget": 1, "authority": 1, "objections": [f"fears for card {CARD}"]}
        await analysis._store(call_id, call.analysis_rev, {
            "summary": f"Wants to pay with {CARD}, OTP {OTP}.", "outcome": "callback_requested",
            "sentiment": "positive", "follow_up": f"Charge {CARD}", "extracted": {"card": CARD}, "lead": signals,
        })
        await feature.run_rescore(ClaimedJob(1, "", {"call_id": call_id}, person.workspace_id, 1, 3, "t"))

    async with system_session() as session:
        mine = lambda model: select(model).where(model.workspace_id == person.workspace_id)  # noqa: E731
        (lead,) = (await session.execute(mine(Lead))).scalars()
        (task,) = (await session.execute(mine(Task))).scalars()
        call = await session.get(Call, call_id)
        stored = [
            lead.next_action, lead.signals, lead.why, task.title, call.call_metadata[SIGNALS_KEY],
            *[e.payload for e in (await session.execute(mine(Event))).scalars()],
            *[a.args_redacted for a in (await session.execute(mine(ToolAudit))).scalars()],
        ]
    assert task.title.startswith(TITLE) and "•••• 1111" in task.title

    shown = {"stored": stored, "home": await get(owner, "home"), "analytics": await get(owner, "analytics?days=7")}
    for path in ("", f"/{lead.id}", f"/{lead.id}/timeline", f"/{lead.id}/scores"):
        answer = await owner.get(f"/api/v1/leads{path}")
        assert answer.status_code == 200, answer.text
        shown[path] = answer.json()
    assert "•••• 1111" in str(shown["home"]["missed"]) and "•••• 1111" in str(shown[f"/{lead.id}/timeline"])

    # What the next call is told about this one.
    told = {}
    monkeypatch.setattr(followup.briefs, "create", lambda session, spec, **_: _keep(told, spec))
    agent = SimpleNamespace(id="a", is_active=True)
    original = followup.get_scoped

    async def scoped_or_agent(session, model, key, **kw):
        return agent if model is followup.Agent else await original(session, model, key, **kw)

    monkeypatch.setattr(followup, "get_scoped", scoped_or_agent)
    lead.agent_id = "a"
    with scoped(person):
        async with session_scope() as session:
            workspace = SimpleNamespace(owner_user_id=person.user_id)
            await followup._recall(
                session, lead, contact, workspace, created_by="t", run_at=None, zone="Asia/Kolkata", key="k", now=NOW
            )
    assert "•••• 1111" in str(told["spec"])
    for where, text in (*shown.items(), ("recall", told["spec"])):
        for secret in (CARD, "1111 1111", OTP):
            assert secret not in str(text), where


async def _keep(told: dict, spec):
    told["spec"] = spec
    return SimpleNamespace(id="b", lead_id=None), True
