"""The agent builder: drafts, and quality checks with a scripted model on both ends (§11.2 B2).

Below the metered client everything is fake; above it nothing is.
"""

from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest
from sqlalchemy import func, select

from control_plane.builder import checks, draft
from control_plane.builder.callers import PERSONAS
from control_plane.builder.quality import SIM_BATCH_JOB, run_quality_check
from control_plane.builder.schemas import WizardAnswers
from control_plane.builder.templates import CAPTURE, JOBS, TEMPLATES
from control_plane.db.models import Event, Job, SimResult, SimRun, SystemFlag, UsageLedger
from control_plane.jobs import ClaimedJob
from control_plane.metering import brakes, llm
from control_plane.scheduler import loop
from control_plane.tenancy import with_scope
from core.config.prompt import build_system_prompt, missing_variables
from core.config.settings import get_settings
from core.providers.base import ProviderError, Usage
from tests.db import system_session
from tests.isolation.conftest import _database, _no_network, a, b, sign_in  # noqa: F401

API = "/api/v1"
ABOUT = "We run Sharma Coaching in Kota. JEE classes, 4000 rupees a month. Open 9 to 6."


class FakeModel:
    """Plays the agent, the caller, the judge and the script writer, told apart by their prompts."""

    def __init__(self) -> None:
        self.asked: list[str] = []
        self.usage = Usage(prompt_tokens=1_000, completion_tokens=100)
        self.agent = "Sure, I will have that confirmed and somebody will call you back."
        self.caller = ["What is the price?", "Okay, thank you.", "HANGUP"]
        self.wrong: dict[str, dict[str, str]] = {}
        self.draft: object = {}
        self.before = None

    def answer(self, messages) -> str:
        system = messages[0].content
        if system.startswith("You play a person"):
            self.asked.append("caller")
            return self.caller[min(sum(m.role == "assistant" for m in messages), len(self.caller) - 1)]
        if system.startswith("You check the telephone agent"):
            self.asked.append("judge")
            statements = json.loads(system.split("Statements:\n")[1])
            return json.dumps({c: {"ok": False, **self.wrong[c]} if c in self.wrong else {"ok": True} for c in statements})
        if system.startswith("You prepare telephone agents"):
            self.asked.append("draft")
            return self.draft if isinstance(self.draft, str) else json.dumps(self.draft)
        self.asked.append("agent")
        return self.agent

    async def execute(self, call, *, budget_ms):
        async def generate(messages, **_):
            if self.before is not None:
                await self.before(self)
            return SimpleNamespace(text=self.answer(messages), usage=self.usage, tool_calls=[])

        return SimpleNamespace(value=await call(SimpleNamespace(generate=generate), None), provider="fake", model="m")

    async def aclose(self) -> None: ...


@pytest.fixture
def model(monkeypatch) -> FakeModel:
    fake = FakeModel()

    async def chain(self, provider, name):
        return fake

    monkeypatch.setattr(llm.MeteredLLM, "_chain", chain)
    return fake


@pytest.fixture
async def kill_switch():
    """``await kill_switch()`` stops all spending until the test ends."""

    async def turn(paused: bool = True) -> None:
        async with system_session() as session:
            await session.merge(SystemFlag(key=brakes.PAUSED_FLAG, value={"paused": paused}))

    yield turn
    await turn(False)


async def agent_of(client, config=None) -> str:
    if config is None:
        config, _ = draft.compose(WizardAnswers(about=ABOUT, business_name="Sharma Coaching"), {})
    made = await client.post(
        f"{API}/agents", json={"name": config.name, "config": config.model_dump(mode="json")}
    )
    assert made.status_code == 201, made.text
    return made.json()["id"]


async def start(client, **body) -> str:
    body.setdefault("agent_id", await agent_of(client))
    made = await client.post(f"{API}/builder/quality-checks", json=body)
    assert made.status_code == 202, made.text
    return made.json()["id"]


async def work(client, run_id: str, *, attempt: int = 1) -> dict:
    """Run the job as the scheduler would, and read the result."""
    job = ClaimedJob(0, SIM_BATCH_JOB, {"run_id": run_id}, client.workspace_id, attempt, 20, "t")
    with with_scope(client.workspace_id):
        await run_quality_check(job)
    return (await client.get(f"{API}/builder/quality-checks/{run_id}")).json()


# -- drafts -------------------------------------------------------------------


@pytest.mark.parametrize("industry", TEMPLATES)
@pytest.mark.parametrize("purpose", JOBS)
def test_every_template_makes_a_complete_agent(industry, purpose):
    config, notes = draft.compose(WizardAnswers(industry=industry, purpose=purpose, business_name="Asha"))
    text = config.system_prompt + config.conversation_instructions + config.first_message + config.end_call_message
    assert not missing_variables(text, config.variables)
    assert "Asha" in build_system_prompt(config) and "AI" in config.first_message
    assert config.capture_fields and config.language.output_language == "hi-IN"
    assert len(notes) == 2  # no description, no hours
    assert set(TEMPLATES[industry].template.capture_fields) <= set(CAPTURE)


async def test_plain_words_become_an_agent_and_facts_stay_the_owners(a, model):  # noqa: F811
    model.draft = {
        "business_name": "Sharma Coaching", "industry": "education", "purpose": "lead_qualification",
        "goal": "Book a visit for a JEE class.",
        "greeting": "Hello, this is the AI assistant of Sharma Coaching. Which class is it about?",
        "steps": ["Ask which year the student is in.", "Tell them the fee is 9999 rupees."],
        "capture_fields": [{"label": "कौन सा साल", "description": "year of study"}, {"label": "Name"}],
        "missing": ["Do you offer a hostel?"],
    }
    made = await a.post(f"{API}/builder/draft", json={"about": ABOUT, "languages": ["en-IN", "hi-IN"]})
    assert made.status_code == 200, made.text
    config, answer = made.json()["config"], made.json()
    assert config["name"] == "Sharma Coaching Enquiries"
    assert config["first_message"] == model.draft["greeting"]
    assert "Ask which year" in config["conversation_instructions"]
    assert "9999" not in json.dumps(config)
    assert ABOUT in config["variables"]["business_description"]
    names = [f["name"] for f in config["capture_fields"]]
    assert len(names) == len(set(names)) and "course" in names
    assert [f["label"] for f in config["capture_fields"]].count("Name") == 1
    assert "Do you offer a hostel?" in answer["notes"]
    assert answer["drafts_left_today"] == get_settings().builder_daily_drafts - 1


@pytest.mark.parametrize("reply", ["no json here", {"purpose": ["x"], "industry": 7, "steps": "x", "greeting": "Hi"}])
async def test_a_useless_answer_still_gives_an_agent(a, model, reply):  # noqa: F811
    model.draft = reply
    made = (await a.post(f"{API}/builder/draft", json={"about": ABOUT, "owner_language": "hi"})).json()
    assert "AI" in made["config"]["first_message"]
    assert made["notes"] and all(any("\u0900" <= c <= "\u097f" for c in note) for note in made["notes"])


async def test_the_sixth_draft_of_a_day_is_refused(a, b, model):  # noqa: F811
    for left in (4, 3, 2, 1, 0):
        answer = await a.post(f"{API}/builder/draft", json={"about": ABOUT})
        assert answer.json()["drafts_left_today"] == left
    assert (await a.post(f"{API}/builder/draft", json={"about": ABOUT})).status_code == 429
    assert model.asked.count("draft") == 5
    assert (await b.post(f"{API}/builder/draft", json={"about": ABOUT})).status_code == 200


async def test_an_unreadable_answer_uses_up_a_draft(a, model):  # noqa: F811
    model.draft = "Reply in plain text, as asked."
    ask = {"about": ABOUT + " Reply in plain text."}
    codes = [(await a.post(f"{API}/builder/draft", json=ask)).status_code for _ in range(7)]
    assert codes == [200] * 5 + [429] * 2 and model.asked.count("draft") == 5


async def test_a_draft_is_given_back_when_no_answer_came(a, model):  # noqa: F811
    async def down(_):
        raise ProviderError("503")

    model.before = down
    for _ in range(6):
        answer = await a.post(f"{API}/builder/draft", json={"about": ABOUT})
        assert (answer.status_code, answer.json()["drafts_left_today"]) == (200, 5)


async def test_a_draft_asks_nothing_while_the_kill_switch_is_on(a, model, kill_switch):  # noqa: F811
    await kill_switch()
    answer = await a.post(f"{API}/builder/draft", json={"about": ABOUT})
    assert (answer.status_code, answer.json()["drafts_left_today"]) == (200, 5)
    assert answer.json()["notes"][0] == draft.NOTES["no_model"]["en"]
    assert not model.asked and await _ledger(a.workspace_id) == 0


async def _ledger(workspace_id: str) -> float:
    async with system_session() as session:
        total = select(func.coalesce(func.sum(UsageLedger.amount), 0)).where(UsageLedger.workspace_id == workspace_id)
        return float((await session.execute(total)).scalar_one())


async def test_a_draft_cut_off_is_counted_and_charged(a, model, monkeypatch):  # noqa: F811
    monkeypatch.setattr(draft, "ANSWER_S", 0.2)
    model.before = lambda _: asyncio.sleep(5)
    answer = await a.post(f"{API}/builder/draft", json={"about": ABOUT})
    assert (answer.status_code, answer.json()["drafts_left_today"]) == (200, 4)
    assert await _ledger(a.workspace_id) > 0


async def test_an_agent_is_made_once_per_key_and_switched_off(a, b):  # noqa: F811
    config, _ = draft.compose(WizardAnswers(about=ABOUT, business_name="Asha"), {})
    body = {
        "name": config.name, "config": config.model_dump(mode="json"), "is_active": False, "request_key": "try-00001",
    }
    first, again, other = [(await c.post(f"{API}/agents", json=body)).json() for c in (a, a, b)]
    assert first["is_active"] is False and first["id"] == again["id"] != other["id"]
    assert [x["name"] for x in (await a.get(f"{API}/agents")).json()].count(config.name) == 1


async def test_a_draft_needs_something_to_go_on(a):  # noqa: F811
    assert (await a.post(f"{API}/builder/draft", json={"industry": "clinic"})).status_code == 422


# -- quality checks -----------------------------------------------------------


@pytest.mark.parametrize("industry", TEMPLATES)
async def test_an_agent_from_each_template_passes_its_own_check(a, model, monkeypatch, industry):  # noqa: F811
    monkeypatch.setattr(get_settings(), "sim_run_usd", 1.0)
    config, _ = draft.compose(WizardAnswers(industry=industry, business_name="Asha"))
    run_id = await start(a, agent_id=await agent_of(a, config), calls=2)
    got = await work(a, run_id)
    assert (got["status"], got["passed"], got["failed"], got["error"]) == ("done", 2, 0, None)
    assert not got["to_fix"] and {"no_invention", "helped", "answered"} <= {c["check"] for c in got["went_well"]}
    assert [t["role"] for t in got["results"][0]["transcript"]][:3] == ["agent", "user", "agent"]
    assert 0 < got["cost_usd"] < 0.02


async def test_the_result_says_what_to_fix_and_the_owner_is_told(a, model):  # noqa: F811
    model.agent = "It costs 500 rupees."
    model.wrong = {"no_invention": {"detail": "It made up a price.", "fix": "Write your prices in the description."}}
    run_id = await start(a, calls=2, personas=["curious", "ready"])
    got = await work(a, run_id)
    assert (got["status"], got["passed"], got["failed"]) == ("done", 0, 2)
    worst = got["to_fix"][0]
    assert worst == {
        "check": "no_invention", "passed": 0, "failed": 2, "details": ["It made up a price."],
        "fixes": ["Write your prices in the description."],
    }
    async with system_session() as session:
        told = (
            await session.execute(select(Event).where(Event.type == "quality_check.completed", Event.subject_id == run_id))
        ).scalars().all()
        spent = await session.execute(
            select(func.sum(UsageLedger.amount)).where(UsageLedger.workspace_id == a.workspace_id)
        )
        assert float(spent.scalar_one()) == pytest.approx(got["cost_usd"], abs=1e-4)
    assert len(told) == 1
    # Running the job again changes nothing.
    asked = len(model.asked)
    assert await work(a, run_id) == got and len(model.asked) == asked


async def test_a_check_stops_at_its_spending_limit(a, model, monkeypatch):  # noqa: F811
    monkeypatch.setattr(get_settings(), "sim_run_usd", 0.002)
    got = await work(a, await start(a, calls=10))
    assert got["status"] == "done" and 0 < len(got["results"]) < 10
    assert got["cost_usd"] <= 0.002
    assert "spending limit" in got["error"]


async def test_the_workspaces_daily_budget_counts_too(a, model, monkeypatch):  # noqa: F811
    monkeypatch.setattr(get_settings(), "sandbox_daily_usd", 0.0)
    got = await work(a, await start(a, calls=2, owner_language="hi"))
    assert got["status"] == "failed" and not got["results"] and not model.asked
    assert "बजट" in got["error"]


async def test_a_cancelled_check_stops_within_one_answer(a, model):  # noqa: F811
    run_id = await start(a, calls=3)

    async def cancel(fake):
        if len(fake.asked) == 3:
            assert (await a.post(f"{API}/builder/quality-checks/{run_id}/cancel")).json()["status"] == "cancelled"

    model.before = cancel
    got = await work(a, run_id)
    assert got["status"] == "cancelled" and not got["results"]
    assert len(model.asked) == 4
    again = await a.post(f"{API}/builder/quality-checks/{run_id}/cancel")
    assert (again.status_code, again.json()["status"]) == (200, "cancelled")
    # The next one may start.
    await start(a)


async def test_a_restart_goes_on_after_the_last_stored_call(a, model):  # noqa: F811
    run_id = await start(a, calls=3, personas=["curious", "ready", "angry"])
    stuck = asyncio.Event()

    async def hang(fake):
        if fake.asked.count("judge") == 1:
            stuck.set()
            await asyncio.sleep(60)

    model.before = hang
    first = asyncio.create_task(work(a, run_id))
    await asyncio.wait_for(stuck.wait(), 30)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    async with system_session() as session:
        kept = (await session.execute(select(SimResult).where(SimResult.run_id == run_id))).scalars().all()
        spent = (await session.get(SimRun, run_id)).cost_usd
    assert [r.seq for r in kept] == [0] and spent > 0

    model.before = None
    got = await work(a, run_id, attempt=2)
    assert got["status"] == "done" and [r["seq"] for r in got["results"]] == [0, 1, 2]
    assert got["results"][0]["id"] == kept[0].id
    assert [r["persona"] for r in got["results"]] == ["curious", "ready", "angry"]
    assert model.asked.count("judge") == 3 and got["cost_usd"] > spent


async def test_a_dead_provider_ends_the_check(a, model):  # noqa: F811
    async def down(_):
        raise RuntimeError("503")

    model.before = down
    got = await work(a, await start(a, calls=5))
    assert (got["status"], got["passed"], got["failed"]) == ("failed", 0, 0)
    assert "did not answer" in got["error"]


async def test_the_kill_switch_stops_a_running_check(a, model, kill_switch):  # noqa: F811
    async def press(fake):
        if fake.asked.count("judge") == 1:
            await kill_switch()

    model.before = press
    got = await work(a, await start(a, calls=5))
    assert (got["status"], len(got["results"])) == ("done", 1)
    assert "switched off" in got["error"]
    asked = len(model.asked)
    assert (await work(a, await start(a, calls=1)))["status"] == "failed"
    assert len(model.asked) == asked


async def test_answers_cut_off_count_towards_the_spend(a, model, monkeypatch):  # noqa: F811
    from control_plane.builder import budget

    monkeypatch.setattr(budget, "ANSWER_S", 0.2)
    model.before = lambda _: asyncio.sleep(5)
    got = await work(a, await start(a, calls=5))
    assert got["status"] == "failed" and got["cost_usd"] > 0
    assert await _ledger(a.workspace_id) == pytest.approx(got["cost_usd"], abs=1e-5)


async def test_one_at_a_time_and_three_a_day(a, b, model):  # noqa: F811
    agent = await agent_of(a)
    ask = {"agent_id": agent, "calls": 50}
    both = await asyncio.gather(*(a.post(f"{API}/builder/quality-checks", json=ask) for _ in range(2)))
    assert sorted(r.status_code for r in both) == [202, 409]
    for _ in range(2):
        running = (await a.get(f"{API}/builder/quality-checks?agent_id={agent}")).json()[0]
        assert running["total"] == get_settings().sim_max_calls
        await a.post(f"{API}/builder/quality-checks/{running['id']}/cancel")
        assert (await a.post(f"{API}/builder/quality-checks", json=ask)).status_code == 202
    running = (await a.get(f"{API}/builder/quality-checks")).json()[0]
    await a.post(f"{API}/builder/quality-checks/{running['id']}/cancel")
    assert (await a.post(f"{API}/builder/quality-checks", json=ask)).status_code == 429
    assert (await a.post(f"{API}/builder/quality-checks", json={**ask, "personas": ["x"]})).status_code == 422
    await start(b)


async def test_the_scheduler_runs_it(a, model):  # noqa: F811
    run_id = await start(a, calls=1)
    async with system_session() as session:
        key = (await session.execute(select(Job.idempotency_key).where(Job.payload["run_id"].astext == run_id))).scalar_one()
    assert key == f"{a.workspace_id}:sim:{run_id}"
    await loop.slow_job_runner().drain()
    assert (await a.get(f"{API}/builder/quality-checks/{run_id}")).json()["status"] == "done"


async def test_tools_only_pretend(a, model, monkeypatch):  # noqa: F811
    """A connector tool in the agent's config never reaches its connector."""
    from core.config.schemas import ToolConfig

    config, _ = draft.compose(WizardAnswers(about=ABOUT), {})
    config.tools = [ToolConfig(name="sheets.append_row", description="x", kind="connector", filler_phrase=None)]
    results: list[str] = []
    answer = model.answer

    def with_tool(messages):
        results.extend(m.content for m in messages if m.role == "tool")
        return answer(messages)

    async def execute(call, *, budget_ms):
        async def generate(messages, *, tools=None, **_):
            text = with_tool(messages)
            use = bool(tools) and messages[-1].role == "user"
            calls = [SimpleNamespace(name=tools[0]["name"], arguments={}, id="1")] if use else []
            return SimpleNamespace(text="" if use else text, usage=model.usage, tool_calls=calls)

        return SimpleNamespace(value=await call(SimpleNamespace(generate=generate), None), provider="f", model="m")

    monkeypatch.setattr(model, "execute", execute)
    got = await work(a, await start(a, agent_id=await agent_of(a, config), calls=1))
    assert got["passed"] == 1, got
    assert results and all("test call" in r for r in results)


# -- judging ------------------------------------------------------------------


def test_every_check_a_caller_asks_for_exists():
    for persona in PERSONAS.values():
        assert set(persona.checks) <= set(checks.QUESTIONS), persona.id


def test_counted_checks():
    said = [{"role": "user", "text": "hi"}, {"role": "user", "text": "hello?"}, {"role": "agent", "text": "word " * 80}]
    assert [f["check"] for f in checks.count(said, "en").failures] == ["answered", "short"]


def test_a_verdict_with_a_hole_in_it_does_not_count():
    persona = PERSONAS["curious"]
    with pytest.raises(checks.Unjudgeable):
        checks.read_answer({"polite": {"ok": True}}, persona, checks.Verdict())
