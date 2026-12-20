"""The analysis job and the metered LLM client under it (§4.5, §6.7). No provider is called."""

from __future__ import annotations

import json
import os
from decimal import Decimal
from types import SimpleNamespace

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest  # noqa: E402
from sqlalchemy import select  # noqa: E402

from control_plane.briefs import lifecycle  # noqa: E402
from control_plane.briefs.analysis import run_analysis_job  # noqa: E402
from control_plane.db.models import DEFAULT_WORKSPACE_ID, Call, UsageLedger, Workspace  # noqa: E402
from control_plane.db.session import session_scope  # noqa: E402
from control_plane.jobs import ClaimedJob  # noqa: E402
from control_plane.metering import llm  # noqa: E402
from control_plane.tenancy import with_scope  # noqa: E402
from control_plane.tenancy.scope import Scope  # noqa: E402
from core.config.enums import UsagePool  # noqa: E402
from core.providers.base import ProviderError, Usage  # noqa: E402
from core.engine.analysis import parse_analysis  # noqa: E402
from tests.compliance_world import clean_slate, roomy  # noqa: E402
from tests.db import system_session  # noqa: E402

WS = DEFAULT_WORKSPACE_ID
REPLY = {
    "summary": "They confirmed Tuesday.", "outcome": "goal_achieved", "sentiment": "positive",
    "extracted": {"day": "Tuesday"}, "follow_up": None,
}


class FakeChain:
    """Answers with the queued replies; an exception is raised."""

    def __init__(self, *replies) -> None:
        self.replies = list(replies)
        self.prompts: list[str] = []
        self.usage = Usage(prompt_tokens=1000, completion_tokens=100)

    async def execute(self, call, *, budget_ms):
        async def generate(messages, **_kwargs):
            self.prompts.append("\n".join(m.content for m in messages))
            reply = self.replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return SimpleNamespace(text=reply, usage=self.usage, tool_calls=[])

        value = await call(SimpleNamespace(generate=generate), None)
        return SimpleNamespace(value=value, provider="fake", model="m")

    async def aclose(self) -> None: ...


@pytest.fixture(autouse=True)
async def _database(monkeypatch):
    roomy(monkeypatch)
    await clean_slate()  # the pools are shared with every test before this one


@pytest.fixture
def chain(monkeypatch) -> FakeChain:
    fake = FakeChain()

    async def build(self, provider, model):
        return fake

    monkeypatch.setattr(llm.MeteredLLM, "_chain", build)
    return fake


async def make_workspace() -> str:
    async with system_session() as session:
        workspace = Workspace(name="Other")
        session.add(workspace)
    return workspace.id


async def ended_call(text: str = "Yes, Tuesday.", workspace_id: str = WS) -> str:
    async with system_session() as session:
        call = Call(workspace_id=workspace_id, direction="inbound", status="in_progress")
        session.add(call)
    with with_scope(workspace_id):
        async with session_scope() as session:
            transcript = [{"speaker": "user", "text": text}] if text else []
            await lifecycle.finalise(session, call.id, status="completed", transcript=transcript)
    return call.id


async def run(call_id: str, *, rev: int = 1, attempt: int = 1, workspace_id: str = WS) -> None:
    job = ClaimedJob(1, "call.analyze", {"call_id": call_id, "rev": rev}, workspace_id, attempt, 3, "o")
    with with_scope(workspace_id):
        await run_analysis_job(job)


async def stored(call_id: str) -> Call:
    async with system_session() as session:
        return await session.get(Call, call_id)


async def spend(source_id: str) -> list[UsageLedger]:
    async with system_session() as session:
        found = await session.execute(select(UsageLedger).where(UsageLedger.source_id == source_id))
        return list(found.scalars())


async def test_analysis_fills_the_record_and_is_metered(chain):
    chain.replies = [f"```json\n{json.dumps(REPLY)}\n```"] * 2
    call_id = await ended_call()
    await run(call_id)
    call = await stored(call_id)
    assert (call.summary, call.outcome, call.analysis_status) == (REPLY["summary"], "goal_achieved", "done")
    assert "Yes, Tuesday." in chain.prompts[0]

    await run(call_id)  # the job ran twice: nothing more is asked or charged
    assert len(chain.prompts) == 1
    (row,) = await spend(f"analyze:{call_id}:1")
    assert (row.source_kind, row.category, row.workspace_id) == ("llm", "usd", WS) and row.amount > 0


async def test_a_retry_rewrites_its_ledger_row(chain, monkeypatch):
    chain.replies = [json.dumps(REPLY)] * 2
    call_id = await ended_call()
    real = lifecycle.update_contact

    async def broken(*_args, **_kwargs):
        raise ConnectionError("database restarting")

    monkeypatch.setattr(lifecycle, "update_contact", broken)
    with pytest.raises(ConnectionError):
        await run(call_id)
    assert (await stored(call_id)).analysis_status == "pending"
    monkeypatch.setattr(lifecycle, "update_contact", real)
    await run(call_id, attempt=2)
    assert (await stored(call_id)).analysis_status == "done"
    assert len(await spend(f"analyze:{call_id}:1")) == 1


async def test_an_outage_fails_the_analysis_only_on_the_last_attempt(chain):
    chain.replies = [ConnectionError("down")] * 2
    call_id = await ended_call()
    for attempt, status in ((1, "pending"), (3, "failed")):
        with pytest.raises(ConnectionError):
            await run(call_id, attempt=attempt)
        call = await stored(call_id)
        assert (call.status, call.analysis_status) == ("completed", status)


@pytest.mark.parametrize("second,status", [("", "failed"), (json.dumps(REPLY), "done")])
async def test_an_unusable_reply_is_asked_for_once_more(chain, second, status):
    chain.replies = ["I cannot help with that.", second]
    call_id = await ended_call()
    await run(call_id)
    assert (await stored(call_id)).analysis_status == status and len(chain.prompts) == 2


@pytest.mark.parametrize("raw", [
    "Here {as asked}:\n" + json.dumps(REPLY) + "\nAnything else {like this}?",
    '<think>{"a": 1}</think>```json\n' + json.dumps(REPLY, indent=1) + "\n```",
])
def test_text_around_the_answer_is_ignored(raw):
    assert parse_analysis(raw)["summary"] == REPLY["summary"]


async def test_json_mode_is_used_where_there_is_one_and_dropped_where_it_is_refused():
    asked = []

    class Adapter:
        id, supports_json_mode, refuses = "x", True, True

        async def generate(self, messages, **options):
            asked.append(options)
            if self.refuses and "response_format" in options:
                raise ProviderError("json_validate_failed", status=400)
            return "reply"

    mode = {"type": "json_object"}
    assert await llm._generate(Adapter(), mode, [], max_tokens=5) == "reply"
    assert asked == [{"max_tokens": 5, "response_format": mode}, {"max_tokens": 5}]
    asked.clear()
    Adapter.supports_json_mode = False
    await llm._generate(Adapter(), mode, [], max_tokens=5)
    assert asked == [{"max_tokens": 5}]


async def test_a_stale_revision_is_dropped(chain):
    call_id = await ended_call()
    await run(call_id, rev=0)
    assert chain.prompts == [] and (await stored(call_id)).analysis_status == "pending"


async def test_silence_is_not_analysed(chain):
    call_id = await ended_call(text="")
    assert (await stored(call_id)).analysis_status == "skipped"
    assert chain.prompts == []


async def test_over_budget_the_provider_is_not_called(chain, monkeypatch):
    from core.config.settings import get_settings

    for cap in ("self_daily_usd", "sandbox_daily_usd", "approved_daily_usd"):
        monkeypatch.setattr(get_settings(), cap, 0.0)
    call_id = await ended_call()
    await run(call_id)
    assert chain.prompts == [] and (await stored(call_id)).analysis_status == "skipped"


async def test_the_budget_is_each_workspaces_own(chain, monkeypatch):
    from core.config.settings import get_settings

    other, another = await make_workspace(), await make_workspace()
    monkeypatch.setattr(get_settings(), "self_daily_usd", 0.01)
    chain.usage = Usage(prompt_tokens=10_000_000, completion_tokens=0)
    chain.replies = ["{}"] * 3

    async def ask(workspace_id: str) -> llm.LLMResult:
        with with_scope(workspace_id):
            client = llm.MeteredLLM(Scope(workspace_id), UsagePool.SELF)
            return await client.generate(
                [{"role": "user", "content": "Hi"}], max_tokens=10, response_format={"type": "json_object"}
            )

    first = await ask(other)
    assert (first.parsed, first.input_tokens) == ({}, 10_000_000) and first.cost_usd > 0.01
    with pytest.raises(llm.BudgetExceeded) as refused:
        await ask(other)
    assert refused.value.reason_code == "USER_CAP_USD"
    await ask(another)


async def test_a_provider_that_reports_no_usage_is_charged_the_estimate(chain):
    chain.usage, chain.replies = Usage(), ["ok"]
    workspace_id = await make_workspace()
    with with_scope(workspace_id):
        client = llm.MeteredLLM(Scope(workspace_id), UsagePool.SELF)
        result = await client.generate([{"role": "user", "content": "Hi"}], max_tokens=500)
    (row,) = await spend(result.request_id)
    assert row.amount == Decimal(str(round(result.cost_usd, 6))) > 0


def test_openai_style_messages_become_the_adapters():
    message = llm._message({
        "role": "assistant", "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}],
        "tool_calls": [{"id": "1", "function": {"name": "f", "arguments": '{"x": 1}'}}],
    })
    assert (message.content, message.tool_calls[0].arguments) == ("a\nb", {"x": 1})
