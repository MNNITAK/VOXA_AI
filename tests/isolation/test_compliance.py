"""The compliance, usage and admin routes, and what the worker may ask (§12)."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from control_plane.api import compliance as routes
from control_plane.db.models import (
    Agent, Call, CallBrief, ConsentRecord, DncEntry, DndRegistry, PlatformDnc, RateLimit, SystemFlag, UserPhone, Workspace,
)
from control_plane.main import app
from control_plane.metering import brakes
from control_plane.metering.ledger import upsert_usage
from control_plane.security.calltoken import mint_call_token
from core.config.settings import get_settings
from core.nlp.optout import QUESTIONS
from tests.db import system_session
from tests.gate import SHARED_DID
from tests.isolation.registry import create_agent, phone

API, INTERNAL = "/api/v1", "/internal/v1"
NOW = datetime.now(UTC)


@pytest.fixture(autouse=True)
async def _flags(_database, monkeypatch):
    monkeypatch.setattr(get_settings(), "shared_did", SHARED_DID)
    yield
    async with system_session() as session:
        for model in (SystemFlag, RateLimit):
            for row in (await session.execute(select(model))).scalars():
                await session.delete(row)


async def add(*rows) -> None:
    async with system_session() as session:
        session.add_all(rows)


# --------------------------------------------------------------------------- #
#  Users
# --------------------------------------------------------------------------- #


async def test_a_users_own_list(a, b):
    number = phone()
    body = {"phone": f"{number[:5]} {number[5:]}", "reason": "asked by mail"}
    first = await a.post(f"{API}/compliance/dnc", json=body)
    again = await a.post(f"{API}/compliance/dnc", json=body)
    assert first.status_code == again.status_code == 201 and first.json() == again.json()
    assert (first.json()["phone"], first.json()["source"]) == (number, "manual")
    assert (await b.get(f"{API}/compliance/dnc")).json() == []
    assert (await a.post(f"{API}/compliance/dnc", json={"phone": "98765"})).status_code == 400
    assert (await b.delete(f"{API}/compliance/dnc/{first.json()['id']}")).status_code == 404
    assert (await a.delete(f"{API}/compliance/dnc/{first.json()['id']}")).status_code == 204
    assert (await a.get(f"{API}/compliance/dnc")).json() == []


async def test_an_opt_out_is_taken_back_only_with_fresh_consent(a):
    number = phone()
    await add(DncEntry(workspace_id=a.workspace_id, phone=number, source="opt_out_unconfirmed", call_id="c"))
    (entry,) = (await a.get(f"{API}/compliance/dnc")).json()
    url = f"{API}/compliance/dnc/{entry['id']}"
    assert (await a.delete(url)).status_code == 409
    assert (await a.post(f"{url}/consent", json={"method": "spoken", "evidence": "ok"})).status_code == 422
    said = {"method": "written", "evidence": "Wrote on 3 March: please call me about my order."}
    assert (await a.post(f"{url}/consent", json=said)).status_code == 204
    assert (await a.get(f"{API}/compliance/dnc")).json() == []
    (consent,) = (await a.get(f"{API}/compliance/consents", params={"phone": number})).json()
    assert (consent["kind"], consent["status"], consent["method"]) == ("marketing", "granted", "written")
    assert consent["evidence"]["note"] == said["evidence"] and consent["evidence"]["opted_out_on_call"] == "c"
    (audit,) = (await a.get(f"{API}/compliance/audit")).json()
    assert (audit["kind"], audit["phone"]) == ("opt_in", number)


async def test_a_check_says_what_the_gate_would(a, b, monkeypatch):
    async def check(client, number, **more):
        response = await client.post(f"{API}/compliance/check", json={"phone": number, **more})
        assert response.status_code == 200, response.text
        return response.json()

    stranger = await check(a, phone())
    assert (stranger["verdict"], stranger["reasons"]) == ("block", ["NOT_APPROVED"])
    own = phone()
    await add(UserPhone(workspace_id=a.workspace_id, user_id=a.user_id, e164=own, verified_at=NOW))
    mine = await check(a, own)
    assert (mine["verdict"], mine["purpose"]) == ("allow", "personal_self")
    assert (await check(b, own))["reasons"] == ["NOT_APPROVED"]
    # Another user's agent looks like one that does not exist.
    theirs = await check(a, own, agent_id=await create_agent(b))
    assert theirs == await check(a, own, agent_id="no-such-agent")
    assert theirs["reasons"] == ["AGENT_NOT_READY"]
    assert (await a.get(f"{API}/compliance/audit")).json() == [], "asking is not calling"

    monkeypatch.setattr(routes, "CHECKS_PER_HOUR", 1)
    assert (await a.post(f"{API}/compliance/check", json={"phone": own})).status_code == 429


async def test_usage_against_the_caps(a, admin):
    async with system_session() as session:
        for category, amount in (("calls", 2), ("seconds", 300), ("usd", 0.15)):
            await upsert_usage(
                session, workspace_id=a.workspace_id, at=datetime.now(UTC), source_kind="call",
                source_id=f"u-{a.workspace_id}"[:64], category=category, pool="self", amount=amount,
            )
    usage = (await a.get(f"{API}/usage")).json()
    settings = get_settings()
    assert (usage["trust_level"], usage["dialing_paused"]) == ("sandbox", False)
    assert datetime.fromisoformat(usage["resets_at"]) > datetime.now(UTC)
    mine, sandbox = usage["classes"]
    assert mine == {
        "id": "self", "calls": {"used": 2, "limit": settings.self_daily_calls},
        "minutes": {"used": 5, "limit": settings.self_daily_minutes}, "usd": {"used": 0.15, "limit": settings.self_daily_usd},
        "reached": ["usd"],
    }
    assert sandbox["id"] == "sandbox" and sandbox["calls"]["limit"] == settings.web_daily_calls
    changed = await admin.patch(
        f"{API}/admin/workspaces/{a.workspace_id}", json={"trust_level": "approved", "caps": {"approved": {"calls": 7}}}
    )
    assert changed.status_code == 200, changed.text
    assert (await a.get(f"{API}/usage")).json()["classes"][2]["calls"] == {"used": 0, "limit": 7}


# --------------------------------------------------------------------------- #
#  Admin
# --------------------------------------------------------------------------- #


async def test_the_kill_switch_and_the_pools(admin, a):
    before = (await admin.get(f"{API}/admin/pools")).json()
    assert before["pools"]["self"]["limit_usd"] == get_settings().pool_self_usd and not before["dialing_paused"]
    changed = (await admin.put(f"{API}/admin/pools", json={"self": 1.5})).json()
    assert changed["pools"]["self"]["limit_usd"] == 1.5
    assert changed["pools"]["approved"]["limit_usd"] == before["pools"]["approved"]["limit_usd"]
    assert before["lifetime"]["limit_usd"] == get_settings().lifetime_cap_usd
    topped_up = (await admin.put(f"{API}/admin/pools", json={"lifetime": 9})).json()
    assert topped_up["lifetime"]["limit_usd"] == 9 and topped_up["pools"]["self"]["limit_usd"] == 1.5
    assert (await a.put(f"{API}/admin/pools", json={"lifetime": 99})).status_code == 403
    for bad in ({"self": -1}, {"other": 1}, {"lifetime": -1}):
        assert (await admin.put(f"{API}/admin/pools", json=bad)).status_code == 422

    paused = (await admin.post(f"{API}/admin/dialing/pause", json={"reason": "fraud"})).json()
    assert paused["dialing_paused"] and paused["dialing"]["reason"] == "fraud"
    assert (await a.get(f"{API}/usage")).json()["dialing_paused"]
    check = await a.post(f"{API}/compliance/check", json={"phone": phone()})
    assert check.json()["reasons"] == ["DIALING_PAUSED"]
    assert not (await admin.post(f"{API}/admin/dialing/resume")).json()["dialing_paused"]
    async with system_session() as session:
        assert not await brakes.dialing_paused(session)


async def test_workspaces_are_approved_and_suspended(admin, a):
    url = f"{API}/admin/workspaces/{a.workspace_id}"
    for bad in ({"trust_level": "root"}, {"caps": {"approved": {"call": 1}}}, {"caps": {"approved": {"calls": -1}}}, {"name": "x"}):
        assert (await admin.patch(url, json=bad)).status_code == 422
    assert (await admin.patch(url, json={"trust_level": "suspended"})).json()["trust_level"] == "suspended"
    async with system_session() as session:
        assert (await session.get(Workspace, a.workspace_id)).trust_level == "suspended"
    assert (await admin.patch(f"{API}/admin/workspaces/nope", json={})).status_code == 404
    assert (await a.patch(url, json={"trust_level": "approved"})).status_code == 403


async def test_a_number_is_registered_by_an_admin_only(admin, a):
    e164 = phone()
    made = await admin.post(f"{API}/admin/numbers", json={"e164": e164, "label": "L", "workspace_id": a.workspace_id})
    assert made.status_code == 201 and made.json()["registered_at"] is None
    url = f"{API}/admin/numbers/{made.json()['id']}"
    body = {"registered": True, "registration_ref": "DLT-1", "outbound_trunk_id": "ST_1"}
    number = (await admin.patch(url, json=body)).json()
    assert number["registered_at"] and (number["registration_ref"], number["outbound_trunk_id"]) == ("DLT-1", "ST_1")
    assert (await admin.patch(url, json={"registered": False})).json()["registered_at"] is None
    # The user's own route does not know these fields.
    await a.patch(f"{API}/numbers/{made.json()['id']}", json={"registered": True, "outbound_trunk_id": "ST_2"})
    (listed,) = [n for n in (await admin.get(f"{API}/admin/numbers")).json() if n["e164"] == e164]
    assert (listed["registered_at"], listed["outbound_trunk_id"]) == (None, "ST_1")


async def test_the_platform_list(admin, a):
    number = phone()
    brief = CallBrief(
        workspace_id=a.workspace_id, created_by="dashboard", kind="scheduled_intent", status="scheduled",
        target_phone=number, tz="Asia/Kolkata", spec={},
    )
    await add(brief)
    assert (await admin.post(f"{API}/admin/platform-dnc", json={"phone": number})).status_code == 201
    async with system_session() as session:
        assert (await session.get(CallBrief, brief.id)).status == "cancelled"
    url = f"{API}/admin/platform-dnc"
    listed = (await admin.get(url, params={"phone": number})).json()
    assert [(r["phone"], r["source"]) for r in listed] == [(number, "admin")]
    path = f"{url}/%2B{number[1:]}"
    assert (await admin.delete(path)).status_code == 422, "say why"
    assert (await admin.delete(path, params={"reason": "wrong number"})).status_code == 204
    assert (await admin.delete(path, params={"reason": "wrong number"})).status_code == 404
    assert (await admin.get(url, params={"phone": number})).json() == []
    (cleared,) = (await admin.get(url, params={"phone": number, "include_cleared": True})).json()
    assert admin.user_id in cleared["cleared_reason"]


async def test_the_dnd_file_is_streamed_in(admin):
    numbers = [phone() for _ in range(3)]
    content = "phone,preference\r\n" + "".join(f"{n[3:]},fully_blocked\r\n" for n in numbers)
    url, dated = f"{API}/admin/dnd/import", {"file_date": "2026-03-01", "replace": False}
    done = await admin.post(url, params=dated, content=content)
    assert done.status_code == 200, done.text
    assert done.json() == {"source": "ncpr_file:2026-03-01", "imported": 3, "invalid": 0, "removed": 0}
    async with system_session() as session:
        assert (await session.get(DndRegistry, numbers[2])).source == "ncpr_file:2026-03-01"
    for bad in ("", "hello\n", b"\xff\xfe\n", "9" * 20_000):
        assert (await admin.post(url, params=dated, content=bad)).status_code == 400
    assert (await admin.post(url, content=content)).status_code == 422


# --------------------------------------------------------------------------- #
#  Worker
# --------------------------------------------------------------------------- #


@pytest.fixture
async def worker(monkeypatch):
    """``post(call, path, body)`` as the worker running that call."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        async def post(path, token, **body):
            headers = {"X-Service-Token": get_settings().service_token, "X-Call-Token": token}
            return await client.post(f"{INTERNAL}{path}", json=body, headers=headers)

        yield post


async def live_call(client, **values) -> tuple[Call, str]:
    token, token_hash = mint_call_token()
    call = Call(
        workspace_id=client.workspace_id, direction="inbound", phone_number=phone(), status="in_progress",
        started_at=NOW, call_token_hash=token_hash, **values,
    )
    await add(call)
    return call, token


async def test_a_worker_acts_only_on_its_own_call(a, b, worker):
    (mine, token), (theirs, _) = await live_call(a), await live_call(b)
    for path, body in (
        (f"/calls/{theirs.id}/transfer", {"destination": "owner"}),
        (f"/calls/{theirs.id}/disclosure-completed", {}),
        ("/optout", {"call_id": theirs.id, "confirmed": True}),
        ("/optout", {"call_id": "no-such-call", "confirmed": True}),
    ):
        assert (await worker(path, token, **body)).status_code == 401
        assert (await worker(path, "", **body)).status_code == 401
    assert mine.id != theirs.id


async def test_a_transfer_is_decided_and_recorded(a, b, worker, monkeypatch):
    monkeypatch.setattr(get_settings(), "transfers_enabled", True)
    monkeypatch.setattr(get_settings(), "self_daily_usd", 1.0)
    own = phone()
    agent = Agent(workspace_id=a.workspace_id, name="A", config={"transfer_number": phone()})
    await add(agent, UserPhone(workspace_id=a.workspace_id, user_id=a.user_id, e164=own, verified_at=NOW))
    call, token = await live_call(a, agent_id=agent.id)
    url = f"/calls/{call.id}/transfer"
    yes = (await worker(url, token, destination="owner")).json()
    assert (yes["allowed"], yes["destination_e164"], yes["reasons"]) == (True, own, [])
    no = (await worker(url, token, destination="front_desk")).json()
    assert (no["allowed"], no["destination_e164"], no["reasons"]) == (False, None, ["NOT_APPROVED"])
    audits = (await a.get(f"{API}/compliance/audit", params={"call_id": call.id})).json()
    assert [(r["id"], r["kind"], r["verdict"]) for r in audits] == [
        (no["audit_id"], "transfer", "block"), (yes["audit_id"], "transfer", "allow"),
    ]
    failed = f"/calls/{call.id}/transfer-failed"
    assert (await worker(failed, token, audit_id=yes["audit_id"], error="X")).json() == {"status": "recorded"}
    assert (await worker(failed, token, audit_id=no["audit_id"])).status_code == 404
    other, theirs = await live_call(b)
    assert (await worker(f"/calls/{other.id}/transfer-failed", theirs, audit_id=yes["audit_id"])).status_code == 404


async def test_the_disclosure_is_reported_once(a, worker):
    call, token = await live_call(a)
    url = f"/calls/{call.id}/disclosure-completed"
    assert [(await worker(url, token)).json()["status"] for _ in range(2)] == ["recorded", "duplicate"]
    (consent,) = (await a.get(f"{API}/compliance/consents", params={"phone": call.phone_number})).json()
    assert (consent["kind"], consent["status"]) == ("ai_disclosure", "notified")


async def test_an_opt_out_from_the_call_itself(a, worker):
    call, token = await live_call(a)
    body = {"call_id": call.id, "confirmed": True, "question": QUESTIONS["en"]}
    unsure = await worker("/optout", token, **body, reply="Hm?")
    assert unsure.json() == {"scope": "workspace"}
    assert (await worker("/optout", token, **body, reply="Yes.")).json() == {"scope": "platform"}
    async with system_session() as session:
        assert (await session.get(PlatformDnc, call.phone_number)).call_id == call.id


async def test_the_final_report_settles_an_opt_out(a, worker):
    """Also when the worker sends it twice."""
    call, token = await live_call(a)
    said = [("user", "Please stop calling me."), ("agent", QUESTIONS["en"]), ("user", "Yes.")]
    report = {"status": "completed", "transcript": [{"speaker": s, "text": t} for s, t in said]}
    for _ in range(2):
        assert (await worker(f"/calls/{call.id}/ended", token, **report)).status_code == 200
    async with system_session() as session:
        assert (await session.get(PlatformDnc, call.phone_number)).source == "opt_out_confirmed"
        consents = await session.execute(select(ConsentRecord).where(ConsentRecord.phone == call.phone_number))
        assert len(consents.scalars().all()) == 1

