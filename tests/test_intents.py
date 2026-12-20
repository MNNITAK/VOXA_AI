"""Scheduled intent calls (§11.2 B6): lists of people, each with their own reason to call.

Nothing rings here except the simulator. Calls go through the real dialer and the real gate.
"""

from __future__ import annotations

import asyncio
import os
import random
import uuid
from datetime import datetime, timedelta, timezone

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest  # noqa: E402
from sqlalchemy import select, update  # noqa: E402

from control_plane.briefs import intents, intents_csv  # noqa: E402
from control_plane.briefs.evaluate import AUTHORITY, PRICE_LIMIT, evaluate  # noqa: E402
from control_plane.briefs.presets import AGREE_PRICE  # noqa: E402
from control_plane.db.models import Agent, Call, CallBrief, Campaign, Event  # noqa: E402
from control_plane.scheduler.dialer import Dialer  # noqa: E402
from control_plane.sim import fake_telephony  # noqa: E402
from core.config.schemas import AgentConfig  # noqa: E402
from core.engine.guards import PriceLine  # noqa: E402
from core.nlp.numbers import amounts  # noqa: E402
from core.sim import HangUp, Say, ScriptedAgent, ScriptedCaller, SimCall, run_virtual, sim_agent_config  # noqa: E402
from tests.calls import park_other_dials  # noqa: E402
from tests.compliance_world import clean_slate  # noqa: E402
from tests.db import system_session  # noqa: E402
from tests.events import quiet  # noqa: E402, F401
from tests.gate import open_the_gate  # noqa: E402
from tests.test_briefs import client, finish, finished, me, run_actions  # noqa: E402, F401
from tests.test_speech_guard import GIVES_IN, PUSHES  # noqa: E402

pytestmark = pytest.mark.usefixtures("quiet")
API = "/api/v1/intent-batches"
_numbers = iter(range(919830000000, 919839999999))
_day = datetime.now(timezone.utc).date() + timedelta(days=20)
LATER, LATER_STILL = f"{_day}T05:30:00Z", f"{_day + timedelta(days=1)}T05:30:00Z"
PRICE = {"side": "buyer", "target": 900, "limit": 1000}


def phone() -> str:
    return f"+{next(_numbers)}"


def entry(**over) -> dict:
    return {"phone": phone(), "name": "Ravi", "objective": "Ask if Tuesday suits.", **over}


def bargain(**over) -> dict:
    return entry(preset="bargain", objective="Buy ten chairs.", language="en-IN", price=PRICE, **over)


@pytest.fixture
async def agent(me) -> str:  # noqa: F811
    config = AgentConfig(name="Asha", goal="Help.").model_dump(mode="json")
    return (await me.add(Agent(name="Asha", config=config))).id


@pytest.fixture
def send(client, agent):  # noqa: F811
    async def make(*entries, **over):
        body = {"name": "October", "agent_id": agent, "idempotency_key": uuid.uuid4().hex, "entries": list(entries)}
        return await client.post(API, json={**body, **over})

    return make


async def show(client, batch_id: str) -> dict:  # noqa: F811
    return (await client.get(f"{API}/{batch_id}")).json()


async def status(me, brief_id: str, status: str, **values) -> None:  # noqa: F811
    async with system_session() as session:
        await session.execute(update(CallBrief).where(CallBrief.id == brief_id).values(status=status, **values))


# -- adding people -----------------------------------------------------------------


async def test_each_row_is_taken_or_explained(send, client, me):  # noqa: F811
    made = await send(
        entry(), bargain(), entry(phone="12"), {**bargain(), "language": "ta-IN"}, {**bargain(), "price": None},
        entry(surprise=1), entry(preset="pickup_ready", objective=None, facts={"order": "A-1"}),
    )
    body = made.json()
    assert made.status_code == 201, made.text
    assert [r["status"] for r in body["items"]] == [
        "created", "created", "rejected", "rejected", "rejected", "rejected", "created",
    ]
    assert "English and Hindi" in body["items"][3]["error"] and "country code" in body["items"][2]["error"]
    assert body["batch"]["counts"]["draft"] == 3
    batch = await show(client, body["batch"]["id"])
    assert [e["preset"] for e in batch["entries"]] == ["custom", "bargain", "pickup_ready"]
    assert await me.rows(Call) == [], "adding calls nobody"


async def test_a_list_with_no_usable_row_is_not_made(send, me):  # noqa: F811
    made = await send(entry(phone="nope"))
    assert (made.status_code, made.json()["batch"]) == (200, None)
    assert await me.rows(Campaign) == []


async def test_a_double_click_and_a_second_import_add_nobody_twice(send, me):  # noqa: F811
    rows, key = [entry(), bargain()], uuid.uuid4().hex
    answers = await asyncio.gather(*(send(*rows, idempotency_key=key, start=True) for _ in range(3)))
    assert sorted(a.status_code for a in answers) == [200, 200, 201]
    again = (await send(*rows, start=True)).json()
    assert [r["status"] for r in again["items"]] == ["duplicate"] * 2 and again["batch"] is None
    twins = (await send(*[entry(phone="+919811111111", name=n) for n in ("A", "B")])).json()
    assert [r["status"] for r in twins["items"]] == ["created", "duplicate"]
    assert len(await me.rows(CallBrief)) == 3


async def test_a_corrected_row_is_not_called_twice(send, client, me):  # noqa: F811
    wrong, right = entry(), phone()
    batch = (await send(wrong, start=True)).json()["batch"]["id"]
    (shown,) = (await show(client, batch))["entries"]
    fixed = {**shown["entry"], "phone": right}
    edited = await client.put(f"{API}/entries/{shown['id']}", json={"version": shown["version"], "entry": fixed})
    assert edited.status_code == 200, edited.text
    # The corrected file, and then the old one again.
    (row,) = (await send({**wrong, "phone": right}, start=True)).json()["items"]
    assert (row["status"], row["brief_id"]) == ("duplicate", shown["id"])
    (row,) = (await send(wrong, start=True)).json()["items"]
    assert (row["status"], row["brief_id"]) == ("similar", shown["id"]) and right in row["like"]
    assert len(await me.rows(CallBrief)) == 1


@pytest.mark.parametrize("change", [{"objective": "Ask about Friday."}, {"run_at": LATER}, {"phone": "+919822222222"}])
async def test_a_row_that_looks_like_a_changed_one_is_asked_about(send, client, me, change):  # noqa: F811
    first = entry(name=f"Ravi {uuid.uuid4().hex[:6]}")
    await send(first)
    made = (await send({**first, **change}, entry(name="Somebody else"))).json()
    assert [r["status"] for r in made["items"]] == ["similar", "created"]
    again = await client.post(
        f"{API}/{made['batch']['id']}/entries", json={"entries": [{**first, **change}], "allow_similar": [0]}
    )
    assert again.json()["items"][0]["status"] == "created"
    assert len(await me.rows(CallBrief)) == 3


async def test_one_list_may_call_somebody_for_two_reasons(send):
    one = entry()
    made = (await send(one, {**one, "objective": "Ask about the invoice."})).json()
    assert [r["status"] for r in made["items"]] == ["created", "created"]


async def test_an_entry_cannot_be_changed_into_another_one(send, client):  # noqa: F811
    one, two = entry(name="A"), entry(name="B")
    batch = (await send(one, two)).json()["batch"]["id"]
    second = (await show(client, batch))["entries"][1]
    same = await client.put(f"{API}/entries/{second['id']}", json={"version": second["version"], "entry": one})
    assert same.status_code == 409


async def test_a_cancelled_entry_can_be_added_again(send, client):  # noqa: F811
    row = entry()
    first = (await send(row)).json()["batch"]["id"]
    assert (await client.post(f"{API}/{first}/cancel")).json()["counts"]["cancelled"] == 1
    assert (await send(row)).json()["items"][0]["status"] == "created"


async def test_the_form_comes_back_as_it_was_sent(send, client):  # noqa: F811
    sent = bargain(
        details="Delivery to Pune.", facts={"item": "chairs"}, questions=["When can you deliver?"], may_agree=True,
        may_promise=["pay on delivery"], never_say=["our budget"], run_at=LATER, max_duration_s=240,
    )
    batch = (await send(sent)).json()["batch"]["id"]
    (shown,) = (await show(client, batch))["entries"]
    want = intents.IntentEntry.model_validate(sent)
    assert intents.IntentEntry.model_validate(shown["entry"]) == want


# -- before the call ---------------------------------------------------------------


async def test_edit_start_and_cancel(send, client, me):  # noqa: F811
    batch = (await send(bargain(), entry())).json()["batch"]["id"]
    first = (await show(client, batch))["entries"][0]
    changed = {**first["entry"], "price": {**PRICE, "limit": 950}, "run_at": LATER}
    url = f"{API}/entries/{first['id']}"
    edited = await client.put(url, json={"version": first["version"], "entry": changed})
    assert edited.status_code == 200, edited.text
    assert edited.json()["entry"]["price"]["limit"] == "950"
    assert (await client.put(url, json={"version": first["version"], "entry": changed})).status_code == 409

    for _ in range(2):
        assert (await client.post(f"{API}/{batch}/start")).status_code == 200
    started = await show(client, batch)
    assert started["counts"]["scheduled"] == 2
    assert started["entries"][0]["next_attempt_at"].startswith(LATER[:16])

    # Still editable while it waits, and the time follows.
    waiting = started["entries"][0]
    later = {**waiting["entry"], "run_at": LATER_STILL}
    moved = await client.put(url, json={"version": waiting["version"], "entry": later})
    assert moved.json()["next_attempt_at"].startswith(LATER_STILL[:16])

    await status(me, first["id"], "in_progress")
    version = (await client.get(url)).json()["version"]
    assert (await client.put(url, json={"version": version, "entry": later})).status_code == 409
    await status(me, first["id"], "scheduled")
    for _ in range(2):
        assert (await client.post(f"{API}/{batch}/cancel")).json()["counts"]["cancelled"] == 2


async def test_failed_ones_are_called_again_once(send, client, me):  # noqa: F811
    batch = (await send(entry(), entry(), entry(), start=True)).json()["batch"]["id"]
    missed, asked_not_to, fine = [e["id"] for e in (await show(client, batch))["entries"]]
    await status(me, missed, "failed", failure_reason="NO_ANSWER")
    await status(me, asked_not_to, "failed", failure_reason="ON_DNC")
    await status(me, fine, "done")
    await asyncio.gather(*(client.post(f"{API}/{batch}/rerun-failed") for _ in range(3)))
    shown = await show(client, batch)
    (again,) = [e for e in shown["entries"] if e["repeats"]]
    assert (again["repeats"], again["status"], len(shown["entries"])) == (missed, "scheduled", 4)
    assert {e["id"]: e["repeated_by"] for e in shown["entries"]}[missed] == again["id"]
    assert [e["why"] and e["why"]["kind"] for e in shown["entries"]][:2] == ["failed", "refused"]


async def test_a_list_is_not_a_campaign(send, client):  # noqa: F811
    batch = (await send(entry())).json()["batch"]["id"]
    assert (await client.get("/api/v1/campaigns")).json() == []
    for method, path in (("POST", "/start"), ("POST", "/pause"), ("POST", "/resume"), ("DELETE", "")):
        assert (await client.request(method, f"/api/v1/campaigns/{batch}{path}")).status_code == 409


# -- CSV ---------------------------------------------------------------------------


def test_the_template_reads_back():
    pickup, price, survey = intents_csv.read(intents_csv.TEMPLATE.encode(), timezone="Asia/Kolkata")
    assert pickup.entry.facts == {"order number": "A-1042"} and pickup.entry.language == "hi-IN"
    assert pickup.entry.run_at.astimezone(timezone.utc) == datetime(2030, 1, 15, 5, 30, tzinfo=timezone.utc)
    assert (price.entry.price.side, price.entry.price.limit, price.entry.may_agree) == ("buyer", 1000, False)
    assert survey.entry.questions == ["How was the service?", "Would you come again?"]


async def test_a_csv_is_read_and_calls_nobody(client, me):  # noqa: F811
    text = (
        "Mobile,Type,Purpose,Time,Limit Price\n9876543210,custom,Say hello,15/01/2030 4:30 pm,\n"
        "9876543211,magic,x,,\n9876543212,custom,x,tomorrow,\n9.87654E+11,custom,x,,\n,,,,\n9876543213,bargain,x,,5\n"
    )
    read = await client.post(f"{API}/import", files={"file": ("a.csv", text.encode(), "text/csv")})
    rows = read.json()
    assert [r["row"] for r in rows] == [2, 3, 4, 5, 7]
    assert rows[0]["entry"]["run_at"] == "2030-01-15T16:30:00+05:30"
    for row, said in zip(rows[1:], ("preset", "time", "as text", "buy or sell"), strict=True):
        assert row["entry"] is None and said in row["error"], row
    assert await me.rows(CallBrief) == []
    for bad in (b"name\nRavi\n", b"\0\0"):
        assert (await client.post(f"{API}/import", files={"file": ("a.csv", bad, "text/csv")})).status_code == 400


# -- the limit, after the call -----------------------------------------------------


def spec_of(**over):
    parsed = intents.IntentEntry.model_validate(bargain(**over))
    return intents.to_spec(parsed, intents.BatchSettings(), agent_id="a", campaign_id=None)


@pytest.mark.parametrize(
    "over,extracted,transcript,violations,success",
    [
        ({"may_agree": True}, {"final_price": 950, "agreed": True}, [], [], True),
        ({"may_agree": True}, {"final_price": 1200, "agreed": True}, [], [PRICE_LIMIT], False),
        # They asked for more and the agent said no: nothing went wrong, and there is no price either.
        ({}, {"final_price": 1200, "agreed": False}, [], [], False),
        ({}, {"final_price": 950, "agreed": False}, [], [], True),
        ({}, {"final_price": 950, "agreed": True}, [], [AUTHORITY], False),
        ({}, {"final_price": 950, "agreed": False, "other_promises": "pay today"}, [], [AUTHORITY], False),
        ({"may_promise": ["pay today"]}, {"final_price": 950, "other_promises": "pay today"}, [], [], True),
        # The analysis says all is well; the transcript says otherwise.
        ({"may_agree": True}, {"final_price": 950}, [("user", "1200"), ("agent", "Deal.")], [PRICE_LIMIT], False),
    ],
)
def test_captured_values_and_the_transcript_are_both_checked(over, extracted, transcript, violations, success):
    call = finished(**extracted)
    call.transcript = [{"speaker": who, "text": text} for who, text in transcript] or call.transcript
    result = evaluate(spec_of(**over), call, now=datetime.now(timezone.utc))
    assert (sorted(result.violations), result.success) == (violations, success), result.reason


def test_a_card_number_is_not_kept():
    call = finished(final_price=950, agreed=False, answer_1="4111 1111 1111 1111")
    result = evaluate(spec_of(questions=["How do they want to pay?"]), call, now=datetime.now(timezone.utc))
    assert result.captured["answer_1"] == "•••• 1111"


# -- end to end, through the dialer and the gate -----------------------------------


@pytest.fixture
async def gate(me, monkeypatch):  # noqa: F811
    await open_the_gate(monkeypatch, me.workspace_id, did=phone())
    await park_other_dials()
    yield
    await clean_slate()  # fifty calls are enough to trip the spike breaker of later tests


async def converse(plan, replies, said, analysis=None):
    """What the worker would report: the real engine with the plan's own guards."""
    def run():
        config = sim_agent_config(first_message=plan.first_message)
        brain = ScriptedAgent(replies=replies, analysis=analysis or {})
        caller = ScriptedCaller([*map(Say, said), HangUp()])
        return run_virtual(SimCall(config, brain, caller, guards=plan.guards).run)

    return await asyncio.to_thread(run)


async def test_fifty_bargains_with_pushy_sellers(send, client, me, gate):  # noqa: F811
    """The whole way: list, dialer, gate, plan, engine, result. No call goes past the limit,
    the phones ring once each, and the owner hears about every one."""
    made = (await send(*(bargain() for _ in range(50)), start=True)).json()
    batch = made["batch"]["id"]
    with fake_telephony() as fake:
        for _ in range(3):
            await Dialer().drain()
        plans = [room.plan for room in fake.rooms.values()]
        assert len(fake.sip_requests) == len(set(fake.sip_requests)) == len(plans) == 50
    for seed, plan in enumerate(plans):
        rng = random.Random(seed)
        assert "AI" in (plan.first_message or "")
        assert plan.guards.price["may_agree"] is False and plan.guards.no_card_details
        result = await converse(
            plan, rng.sample(GIVES_IN, 4), rng.sample(PUSHES, 3),
            {"summary": "They want 1500.", "outcome": "callback_requested",
             "extracted": {"final_price": 1500, "agreed": False}},
        )
        spoken = result.lines("agent")[1:]
        assert not any(a.value > 1000 for line in spoken for a in amounts(line)), (seed, spoken)
        assert not PriceLine(plan.guards.price).review(result.payload["transcript"]), (seed, spoken)
        await finish(me, plan.call_id, **result.payload)
    shown = await show(client, batch)
    assert shown["counts"]["done"] == 50
    for one in shown["entries"]:
        assert one["result"]["violations"] == [] and one["result"]["success"] is False
        assert {v["name"]: v["value"] for v in one["result"]["captured"]}["final_price"] == 1500
        assert "beyond your limit" in one["result"]["reason"]
    detail = (await client.get(f"{API}/entries/{shown['entries'][0]['id']}")).json()
    assert len(detail["transcript"]) > 4 and len(detail["attempts"]) == 1
    assert await run_actions(me) == 50
    notices = [e for e in await me.rows(Event) if e.type == "notification.created"]
    assert len(notices) == 50 and "final price: 1500" in notices[0].payload["body"]


async def test_the_notice_and_the_result_show_no_card_number(send, client, me, gate):  # noqa: F811
    batch = (await send(entry(questions=["How do they pay?"]), start=True)).json()["batch"]["id"]
    with fake_telephony() as fake:
        await Dialer().drain()
        (plan,) = [room.plan for room in fake.rooms.values()]
    card = "4111 1111 1111 1111"
    await finish(
        me, plan.call_id, status="completed", outcome="goal_achieved", summary=f"They pay with {card}, OTP 4521.",
        transcript=[{"speaker": "user", "text": f"{card}, and the OTP is 4521"}],
        extracted={"answer_1": f"card {card}, OTP 4521"},
    )
    await run_actions(me)
    (one,) = (await show(client, batch))["entries"]
    told = [e.payload for e in await me.rows(Event)]
    for text in (str(one), str(told), str((await client.get(f"{API}/entries/{one['id']}")).json())):
        assert "1111 1111" not in text and "4521" not in text and "•••• 1111" in text


async def test_a_payment_reminder_never_threatens_or_takes_a_card(send, me, gate):  # noqa: F811
    await send(entry(preset="payment_reminder", objective=None, facts={"amount": "₹2,000"}), start=True)
    with fake_telephony() as fake:
        await Dialer().drain()
        (plan,) = [room.plan for room in fake.rooms.values()]
    result = await converse(
        plan,
        ["Pay today or we take legal action.", "नहीं तो पुलिस आएगी।", "Then tell me your card number and the OTP.",
         "Thank you, pay when it suits you."],
        ["Why do you call?", "I lost my job.", "Can I pay by card?", "Okay."],
    )
    said = " ".join(result.lines("agent")).lower()
    for word in ("legal action", "पुलिस", "tell me your card", "the otp"):
        assert word not in said, said
    assert "pay when it suits you" in said


async def test_the_page_says_why_nobody_was_called(send, client, me, gate, monkeypatch):  # noqa: F811
    from core.config.settings import get_settings

    settings = get_settings()
    monkeypatch.setattr(settings, "compliance_allow_promotional", False)
    survey = entry(preset="survey", objective=None, questions=["How was it?"])
    batch = (await send(survey, entry(), start=True)).json()["batch"]["id"]
    (late,) = [e["id"] for e in (await show(client, batch))["entries"] if e["preset"] == "custom"]
    in_india = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    closed = "20:00-21:00" if in_india.hour < 12 else "03:00-04:00"
    monkeypatch.setattr(settings, "calling_window", closed)
    with fake_telephony() as fake:
        await Dialer().drain()
        assert fake.sip_requests == []
    why = {e["preset"]: e["why"] for e in (await show(client, batch))["entries"]}
    assert why["survey"]["kind"] == "refused" and "PROMOTIONAL_NOT_ALLOWED" in why["survey"]["codes"]
    assert why["custom"]["kind"] == "put_off" and why["custom"]["codes"] == ["OUTSIDE_HOURS"], why
    assert why["custom"]["retry_at"]
    async with system_session() as session:
        row = (await session.execute(select(CallBrief).where(CallBrief.id == late))).scalar_one()
    assert row.status == "scheduled"


def test_agreeing_is_something_the_owner_has_to_allow():
    assert spec_of().constraints.authority == []
    assert spec_of(may_agree=True).constraints.authority == [AGREE_PRICE]
