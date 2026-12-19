"""Leads: scores from calls with their reason, the owner's changes, CSV (§11.2 B3)."""

from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import random
from datetime import timedelta
from types import SimpleNamespace

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest
from httpx import ASGITransport, AsyncClient

from control_plane.briefs import lifecycle
from control_plane.briefs.analysis import run_analysis_job
from control_plane.db.models import (
    DEFAULT_WORKSPACE_ID,
    Call,
    CallBrief,
    Contact,
    DncEntry,
    Event,
    Job,
    Lead,
    LeadScoreHistory,
    UserPhone,
)
from control_plane.db.session import session_scope
from control_plane.jobs import ClaimedJob
from control_plane.leads import csvio, feature, service
from control_plane.leads.schemas import LeadSignals, ScoringPolicy
from control_plane.leads.scoring import LeadFacts, breakdown, explain, next_step, score
from control_plane.metering import llm
from control_plane.services import contacts
from control_plane.tenancy import with_scope
from core.engine.analysis import parse_analysis
from core.utils.clock import system_clock
from sqlalchemy import select
from tests.compliance_world import clean_slate
from tests.db import system_session
from tests.events import Tenant, make_tenant
from tests.test_call_analysis import FakeChain

API = "/api/v1/leads"
KEEN = {"intent": 1, "timeline": 1, "budget": 1, "authority": 1, "urgency": 1, "engagement": 1, "sentiment": 1}


@pytest.fixture(autouse=True)
async def _database():
    await clean_slate()  # money that earlier tests spent pauses the analysis


@pytest.fixture
async def tenant() -> Tenant:
    return await make_tenant()


@pytest.fixture
def chain(monkeypatch) -> FakeChain:
    fake = FakeChain()

    async def build(self, provider, model):
        return fake

    monkeypatch.setattr(llm.MeteredLLM, "_chain", build)
    return fake


@pytest.fixture
async def client():
    from control_plane.main import app

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


def phone() -> str:
    return f"+919{random.randrange(10**9):09d}"


# -- arithmetic ---------------------------------------------------------------


def points(signals: dict, **facts) -> tuple[int, str]:
    result = score(LeadSignals(**signals), LeadFacts(**facts), ScoringPolicy())
    return result.score, result.temperature


@pytest.mark.parametrize(
    ("signals", "facts", "expected"),
    [
        (KEEN, {}, (95, "hot")),
        ({"intent": 1, "timeline": 1, "budget": 1, "authority": 1}, {}, (70, "hot")),
        ({"intent": 1, "budget": 1}, {}, (40, "warm")),
        ({}, {}, (0, "cold")),
        (KEEN | {"objections": ["price"]}, {}, (90, "hot")),
        (KEEN | {"objections": ["a", "b", "c", "d", "e"]}, {}, (80, "hot")),
        ({"objections": ["price"]}, {}, (0, "cold")),
        (KEEN, {"no_answer_streak": 2}, (95, "hot")),
        (KEEN, {"no_answer_streak": 3}, (85, "hot")),
        (KEEN | {"not_interested": True}, {}, (20, "cold")),
        ({"not_interested": True}, {}, (0, "cold")),
        ({}, {"booked": True}, (85, "hot")),
        (KEEN, {"booked": True}, (95, "hot")),
        # The last rule wins.
        ({"not_interested": True}, {"booked": True}, (85, "hot")),
        (KEEN, {"booked": True, "opted_out": True}, (0, "cold")),
    ],
)
def test_weights_and_overrides(signals, facts, expected):
    assert points(signals, **facts) == expected


def test_the_reason_names_what_counted():
    signals = LeadSignals(intent=0.9, budget=0.2, objections=["too far away"])
    facts = LeadFacts(no_answer_streak=3)
    result = score(signals, facts, ScoringPolicy())
    why = explain(signals, facts, result)
    for said in ("clearly interested", "budget is a problem", "too far away", "3 times in a row"):
        assert said in why.lower()
    assert breakdown(signals, facts, result, next_step(signals, facts, result)) == {
        "points": {"intent": 22, "budget": 3, "objections": -5}, "objections": ["too far away"],
        "overrides": ["no_answer"], "no_answer_streak": 3, "next": "try_other_time",
    }


def test_unusable_signals_are_unknown():
    raw = {"intent": 7, "budget": "high", "timeline": True, "urgency": 0.4, "objections": ["x", 3, "x", " "],
           "not_interested": "yes"}
    lead = parse_analysis(json.dumps({"summary": "s", "lead": raw}))["lead"]
    assert lead == {"urgency": 0.4, "objections": ["x"], "not_interested": False, "booked": False}
    assert "lead" not in parse_analysis('{"summary": "s", "lead": "hot"}')


# -- calls --------------------------------------------------------------------


def job(kind: str, payload: dict, tenant: Tenant) -> ClaimedJob:
    return ClaimedJob(1, kind, payload, tenant.workspace_id, 1, 3, "o")


async def consume(tenant: Tenant, call_id: str) -> None:
    """What the dispatcher and the job runner do with the call's events."""
    for event in [e for e in await tenant.rows(Event) if e.subject_id == call_id]:
        for found in feature.rescore_after_call(event):
            with tenant.scope():
                await feature.run_rescore(job(found.kind, found.payload, tenant))


async def a_call(tenant: Tenant, number: str, chain: FakeChain | None = None, *, status="completed",
                 outcome="partial", follow_up="", lead: dict | None = None, **fields) -> str:
    async with system_session() as session:
        call = Call(workspace_id=tenant.workspace_id, direction="outbound", status="in_progress",
                    phone_number=number, **fields)
        session.add(call)
    talked = status == "completed"
    with tenant.scope():
        async with session_scope() as session:
            await lifecycle.finalise(
                session, call.id, status=status,
                transcript=[{"speaker": "user", "text": "Hello."}] if talked else None,
            )
        if talked and chain is not None:
            reply = {"summary": "They talked.", "outcome": outcome, "sentiment": "neutral", "extracted": {},
                     "follow_up": follow_up}
            chain.replies = [json.dumps(reply | ({"lead": lead} if lead is not None else {}))]
            await run_analysis_job(job("call.analyze", {"call_id": call.id, "rev": 1}, tenant))
    await consume(tenant, call.id)
    return call.id


async def test_three_calls_change_the_score_and_say_why(chain, tenant):
    number = phone()
    await a_call(tenant, number, chain, lead={"intent": 0.4, "budget": 0.5, "engagement": 0.5})
    (lead,) = await tenant.rows(Lead)
    assert (lead.stage, lead.temperature, lead.source) == ("contacted", "cold", "call")
    assert '"lead"' in chain.prompts[0]

    await a_call(tenant, number, chain, follow_up="Send the price list",
                 lead={"intent": 0.9, "timeline": 0.8, "objections": ["the price"]})
    (warm,) = await tenant.rows(Lead)
    assert warm.temperature == "warm" and warm.score > lead.score
    assert "the price" in warm.why and warm.next_action == "Send the price list"
    assert warm.signals["budget"] == 0.5  # known from the first call

    await a_call(tenant, number, chain, lead=KEEN | {"booked": True}, outcome="goal_achieved")
    (hot,) = await tenant.rows(Lead)
    assert (hot.score, hot.temperature, hot.stage, hot.interactions) == (95, "hot", "booked", 3)
    assert "Booked" in hot.why and hot.followup_state == "stopped"

    history = await tenant.rows(LeadScoreHistory)
    assert [h.previous_score for h in history] == [None, lead.score, warm.score]
    types = [e.type for e in await tenant.rows(Event) if e.type.startswith("lead.")]
    assert types == ["lead.created", "lead.scored", "lead.scored", "lead.scored"]
    (contact,) = await tenant.rows(Contact)
    assert "lead" not in contact.fields and "intent" not in contact.fields


async def test_nobody_answering_costs_points_from_the_third_time(chain, tenant):
    number = phone()
    await a_call(tenant, number, chain, lead=KEEN)
    scores = []
    for status in ("no_answer", "busy", "declined"):
        await a_call(tenant, number, status=status)
        (lead,) = await tenant.rows(Lead)
        scores.append(lead.score)
    assert scores == [95, 95, 85] and lead.no_answer_streak == 3 and "3 times in a row" in lead.why
    await a_call(tenant, number, chain, lead={})
    (lead,) = await tenant.rows(Lead)
    assert (lead.score, lead.no_answer_streak) == (95, 0)


async def test_not_interested_and_opted_out(chain, tenant):
    number = phone()
    await a_call(tenant, number, chain, lead=KEEN | {"not_interested": True}, outcome="not_interested")
    (lead,) = await tenant.rows(Lead)
    assert (lead.score, lead.followup_state, lead.stage) == (20, "stopped", "contacted")
    await tenant.add(DncEntry(phone=number, source="manual"))
    await a_call(tenant, number, chain, lead=KEEN, follow_up="Call tomorrow")
    (lead,) = await tenant.rows(Lead)
    assert lead.score == 0 and lead.next_action.startswith("Do not call")


async def test_two_jobs_at_once_score_once(chain, tenant):
    number = phone()
    call_id = await a_call(tenant, number, chain, lead=KEEN)
    async with system_session() as session:
        for lead in (await session.execute(select(Lead).where(Lead.workspace_id == tenant.workspace_id))).scalars():
            await session.delete(lead)

    async def run() -> None:
        with tenant.scope():
            await feature.run_rescore(job("lead.rescore", {"call_id": call_id}, tenant))

    await asyncio.gather(run(), run(), run())
    (lead,) = await tenant.rows(Lead)
    assert lead.interactions == 1 and len(await tenant.rows(LeadScoreHistory)) == 1


async def test_a_simulated_call_brings_its_own_analysis(tenant):
    async with system_session() as session:
        call = Call(workspace_id=tenant.workspace_id, status="in_progress", phone_number=phone())
        session.add(call)
    with tenant.scope():
        async with session_scope() as session:
            await lifecycle.finalise(session, call.id, status="completed", transcript=[{"speaker": "user", "text": "No."}],
                                     summary="No.", outcome="not_interested", sentiment="negative", extracted={})
    await consume(tenant, call.id)
    (lead,) = await tenant.rows(Lead)
    assert lead.score == 0 and "not interested" in lead.why


async def test_personal_calls_make_no_lead_and_a_demo_one_of_its_own(chain, tenant):
    number = phone()
    await a_call(tenant, number, chain, lead=None, principal="user")
    assert '"lead"' not in chain.prompts[0] and not await tenant.rows(Lead)

    await tenant.add(UserPhone(user_id=tenant.user_id, e164=number, verified_at=system_clock.now()))
    await a_call(tenant, number, chain)
    assert not await tenant.rows(Lead)

    brief = await tenant.add(
        CallBrief(user_id=tenant.user_id, kind="recall", self_demo=True, target_phone=number, spec={})
    )
    await a_call(tenant, number, chain, lead=KEEN, brief_id=brief.id, principal="user")
    (lead,) = await tenant.rows(Lead)
    assert lead.is_demo and lead.score == 95


async def test_an_older_call_analysed_late_does_not_win(chain, tenant):
    number = phone()
    await a_call(tenant, number, chain, lead={"intent": 1})
    async with system_session() as session:
        call = Call(workspace_id=tenant.workspace_id, status="completed", phone_number=number, analysis_rev=1,
                    analysis_status="done", ended_at=system_clock.now() - timedelta(days=1),
                    contact_id=(await tenant.rows(Contact))[0].id,
                    call_metadata={"lead_signals": {"intent": 0.1, "budget": 1, "not_interested": True}})
        session.add(call)
    with tenant.scope():
        await feature.run_rescore(job("lead.rescore", {"call_id": call.id}, tenant))
    (lead,) = await tenant.rows(Lead)
    assert (lead.signals["intent"], lead.signals["budget"], lead.signals["not_interested"]) == (1, 1, False)
    assert lead.last_call_id != call.id


# -- the owner, through the API (the caller is the default workspace) ---------


async def make_lead(**fields) -> Lead:
    with with_scope(DEFAULT_WORKSPACE_ID):
        async with session_scope() as session:
            contact = await contacts.resolve(
                session, phone(), workspace_id=DEFAULT_WORKSPACE_ID, name=fields.pop("name", None)
            )
            lead, _ = await service.ensure(session, contact, source="call", demo=fields.pop("is_demo", False))
            for name, value in fields.items():
                setattr(lead, name, value)
            if lead.signals:
                await service.rescore(session, lead, ScoringPolicy())
    return lead


async def test_the_owner_changes_a_lead_and_calls_do_not_undo_it(client):
    lead = await make_lead(signals=LeadSignals(intent=1).model_dump(), no_answer_streak=0)
    url = f"{API}/{lead.id}"

    async def change(**body) -> dict:
        answer = await client.patch(url, json=body)
        assert answer.status_code == 200, answer.text
        return answer.json()

    booked = await change(stage="booked", tags=["vip", " vip ", ""], notes="Prefers mornings")
    assert (booked["score"], booked["temperature"], booked["tags"]) == (85, "hot", ["vip"])
    assert booked["followup_state"] == "stopped" and booked["breakdown"]["overrides"] == ["booked"]
    back = await change(stage="qualified")
    assert (back["score"], back["followup_state"]) == (25, "paused")
    assert (await change(followup_state="active"))["followup_state"] == "active"

    lost = (await client.post(f"{url}/mark-lost", json={"reason": "Chose another"})).json()
    assert (lost["stage"], lost["lost_reason"], lost["followup_state"]) == ("lost", "Chose another", "stopped")
    assert (await client.patch(url, json={"followup_state": "active"})).status_code == 409
    assert (await client.patch(url, json={"followup_state": "parked"})).status_code == 422
    with with_scope(DEFAULT_WORKSPACE_ID):
        async with session_scope() as session:
            locked = await service.lock(session, lead.id)
            service._move_forward(locked, "booked")
            assert locked.stage == "lost"

    history = (await client.get(f"{url}/scores")).json()
    assert [h["score"] for h in history] == [25, 85, 25]
    items = (await client.get(f"{url}/timeline")).json()
    assert [i["title"] for i in items if i["kind"] == "stage"] == ["lost", "qualified", "booked"]
    assert items == sorted(items, key=lambda i: i["at"], reverse=True)


async def test_list_filters_search_and_sort(client):
    name = f"Asha {random.randrange(10**9)}"
    cold = await make_lead(name=name, signals=LeadSignals(intent=0.5).model_dump(), tags=["delhi"])
    hot = await make_lead(name=name, signals=LeadSignals(**KEEN).model_dump())
    demo = await make_lead(name=name, is_demo=True)

    async def ids(**params) -> list[str]:
        answer = (await client.get(API, params={"search": name.lower(), **params})).json()
        assert answer["total"] == len(answer["items"])
        return [item["id"] for item in answer["items"]]

    assert await ids() == [hot.id, cold.id]
    assert await ids(temperature="hot") == [hot.id]
    assert await ids(tag="delhi") == [cold.id]
    assert await ids(stage="won") == []
    assert await ids(demo=True) == [demo.id]
    assert await ids(search="%_%") == []
    assert len(await ids(sort="recent")) == len(await ids(sort="next_followup")) == 2


async def test_new_weights_score_the_open_leads_again(client):
    open_ = await make_lead(signals=LeadSignals(intent=1).model_dump())
    won = await make_lead(signals=LeadSignals(intent=1).model_dump(), stage="won")
    policy = (await client.get(f"{API}/policy")).json()
    original = json.loads(json.dumps(policy))
    try:
        policy["scoring"]["weights"]["intent"] = 50
        assert (await client.put(f"{API}/policy", json=policy)).json() == policy
        assert (await client.get(f"{API}/policy")).json() == policy
        async with system_session() as session:
            found = await session.execute(select(Job).where(Job.kind == feature.RESCORE_ALL_JOB))
            assert found.scalars().first() is not None
        with with_scope(DEFAULT_WORKSPACE_ID):
            await feature.run_rescore_all(SimpleNamespace(payload={}))
        assert (await client.get(f"{API}/{open_.id}")).json()["score"] == 50
        assert (await client.get(f"{API}/{won.id}")).json()["score"] == 85
        policy["scoring"]["warm_from"] = 90
        assert (await client.put(f"{API}/policy", json=policy)).status_code == 422
    finally:
        await client.put(f"{API}/policy", json=original)


# -- CSV ----------------------------------------------------------------------


async def upload(client, text: str | bytes):
    return await client.post(f"{API}/import", files={"file": ("leads.csv", text, "text/csv")})


async def test_csv_in_and_out(client):
    one, two, three = phone(), phone(), phone()
    text = (
        "Mobile,Name,Stage,Tags,Notes\n"
        f"{one},आशा,qualified,delhi; vip,=HYPERLINK(1)\n"
        f"{two[3:]},Ravi,,,\n"  # without +91
        f"{three[1:]},Mia,booked,,\n"  # Excel ate the +
        "12,Nobody,,,\n"
        f"{phone()},Bad,maybe,,\n"
        "9.19877E+11,Short,,,\n"
        ",,,,\n"
    )
    answer = (await upload(client, text)).json()
    assert (answer["created"], answer["updated"]) == (3, 0)
    assert [r["row"] for r in answer["rejected"]] == [5, 6, 7]
    assert (await upload(client, text)).json()["updated"] == 3

    exported = await client.get(f"{API}/export")
    assert exported.headers["content-type"].startswith("text/csv")
    rows = {r["phone"]: r for r in csv.DictReader(io.StringIO(exported.content.decode("utf-8-sig")))}
    assert rows[one]["notes"] == "'=HYPERLINK(1)"  # a spreadsheet shows it and does not run it
    assert (rows[one]["name"], rows[one]["stage"], rows[one]["tags"]) == ("आशा", "qualified", "delhi; vip")
    assert rows[two]["name"] == "Ravi" and rows[three]["stage"] == "booked"

    again, rejected = csvio.read(exported.content, max_rows=100_000)
    assert again[one]["notes"] == "=HYPERLINK(1)" and one in again
    assert not [r for r in rejected if "shortened" in r["error"]]
    assert not await _calls_to(one, two, three)


async def _calls_to(*numbers: str) -> list[Call]:
    async with system_session() as session:
        return list((await session.execute(select(Call).where(Call.phone_number.in_(numbers)))).scalars())


async def test_files_that_cannot_be_used(client, monkeypatch):
    assert (await upload(client, "name,stage\nA,new\n")).status_code == 400
    assert (await upload(client, b"PK\x03\x04\x00\x00")).status_code == 400
    with pytest.raises(csvio.BadFile, match="too many rows"):
        csvio.read(f"phone\n{phone()}\n{phone()}\n".encode(), max_rows=1)


async def test_calls_that_end_before_they_are_analysed_count_once_each(chain, tenant):
    number, ids = phone(), []
    for _ in range(2):
        ids.append(await a_call(tenant, number))
    for call_id in ids:
        chain.replies = [json.dumps({"summary": "They talked.", "outcome": "partial", "sentiment": "neutral",
                                     "extracted": {}, "lead": KEEN})]
        with tenant.scope():
            await run_analysis_job(job("call.analyze", {"call_id": call_id, "rev": 1}, tenant))
    for call_id in ids:
        await consume(tenant, call_id)
    (lead,) = await tenant.rows(Lead)
    assert lead.interactions == 2


async def test_an_import_and_new_weights_at_once_do_not_wait_for_each_other(tenant):
    rows = {phone(): {"name": "", "stage": None, "tags": ["x"], "notes": ""} for _ in range(60)}

    async def load() -> None:
        with tenant.scope():
            async with session_scope() as session:
                await csvio.store(session, rows, [], ScoringPolicy())

    async def weigh() -> None:
        with tenant.scope():
            async with session_scope() as session:
                await service.rescore_open(session, "")

    await load()
    async with system_session() as session:
        found = await session.execute(select(Lead).where(Lead.workspace_id == tenant.workspace_id))
        for lead in found.scalars():
            lead.scored_at = system_clock.now()
    await asyncio.gather(*(act() for _ in range(3) for act in (load, weigh)))
    assert len(await tenant.rows(Lead)) == 60
