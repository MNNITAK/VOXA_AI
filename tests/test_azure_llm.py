"""Azure as a language model: the adapter, its key and prices, and the comparison. No real provider is contacted."""

from __future__ import annotations

import asyncio
import json
import os
import uuid

import pytest
from aiohttp import web
from httpx import ASGITransport
from sqlalchemy import delete, select

from bench import llm_cases, llm_compare
from control_plane.db.models import Credential, SystemFlag, UsageLedger
from control_plane.main import app
from control_plane.metering.brakes import PAUSED_FLAG
from control_plane.metering.llm import MeteredLLM
from control_plane.tenancy import system_scope
from core.config.enums import Modality, UsagePool
from core.config.schemas import ProviderChain, ProviderLink
from core.config.settings import get_settings
from core.providers import registry
from core.providers.base import (
    Message,
    ProviderAuthError,
    ProviderBadRequest,
    ProviderError,
    ProviderNotConfigured,
    ProviderRateLimited,
    ToolCall,
)
from core.providers.chain import BREAKERS
from core.providers.http import HTTPClient
from core.providers.llm import azure
from core.providers.llm.azure import UNKNOWN_PRICE, AzureLLM, base_of
from core.providers.registry import DictCredentialResolver
from tests.azure_server import KEY, FakeAzure
from tests.connector_kit import API, http_client, ready
from tests.db import system_session
from worker.bridge import ControlPlaneClient

HI = [Message(role="user", content="hi")]
ENDPOINT = "https://voxa-test.services.ai.azure.com"
TOOL = {"name": "reminder_create", "description": "", "parameters": {"type": "object", "properties": {}}}


@pytest.fixture(autouse=True)
def forget(monkeypatch):
    azure._LEARNED.clear()
    BREAKERS._breakers.clear()
    monkeypatch.delenv("AZURE_OPENAI_ENDPOINT", raising=False)
    monkeypatch.delenv("AZURE_OPENAI_API_KEY", raising=False)
    yield
    azure._LEARNED.clear()
    BREAKERS._breakers.clear()


@pytest.fixture
async def server(monkeypatch):
    fake = FakeAzure()
    runner, base = await fake.start()
    url = HTTPClient._url
    monkeypatch.setattr(
        HTTPClient, "_url", lambda self, path: url(self, path).replace(f"{ENDPOINT}/openai/v1", base)
    )
    yield fake
    await runner.cleanup()


def adapter(model: str, *, key: str = KEY, **options) -> AzureLLM:
    return AzureLLM(credential=key, model=model, endpoint=ENDPOINT, **options)


async def spoken(llm, **options):
    return [delta async for delta in llm.stream(HI, **options)]


# --- where the key may go ------------------------------------------------- #


@pytest.mark.parametrize("pasted, base", [
    ("https://voxa.openai.azure.com", "https://voxa.openai.azure.com/openai/v1"),
    (" https://Voxa.openai.azure.com/openai/v1/responses?api-version=x ", "https://voxa.openai.azure.com/openai/v1"),
    ("https://voxa.services.ai.azure.com/api/projects/main", "https://voxa.services.ai.azure.com/openai/v1"),
    ("voxa.cognitiveservices.azure.com/", "https://voxa.cognitiveservices.azure.com/openai/v1"),
])
def test_any_address_from_the_portal_becomes_the_base(pasted, base):
    assert base_of(pasted) == base


@pytest.mark.parametrize("pasted", [
    "", "http://voxa.openai.azure.com", "https://openai.azure.com", "https://evil.com/.openai.azure.com",
    "https://voxa.openai.azure.com.evil.com", "https://voxa.openai.azure.com@evil.com",
    "https://evil.com#.openai.azure.com", "https://voxa.openai.azure.com:8443", "https://evilopenai.azure.com",
    "https://a.b.openai.azure.com", "https://voxa.openai.azure.com:x",
])
def test_the_key_goes_to_no_other_host(pasted):
    with pytest.raises(ValueError, match="must be an https address"):
        base_of(pasted)


def test_an_agent_cannot_choose_the_endpoint_or_the_price():
    link = ProviderLink(
        provider="azure", model="x",
        options={"endpoint": "https://other.openai.azure.com", "deployments": [], "reasoning_effort": "low"},
    )
    assert registry.link_options(link) == {"reasoning_effort": "low"}
    keys = DictCredentialResolver({"azure_openai": "k"}, {"azure_openai": {"endpoint": ENDPOINT}})
    assert registry.build(Modality.LLM, link, keys)._base.startswith(ENDPOINT)


def test_the_speech_key_is_another_key():
    speech = DictCredentialResolver({"azure": "speech"})
    assert speech.get("azure", "stt") == "speech" and speech.get("azure", "llm") is None
    both = DictCredentialResolver({"azure": "speech", "azure_openai": "models"})
    assert both.get("azure", "llm") == "models" and both.get("azure", "tts") == "speech"


# --- requests --------------------------------------------------------------- #


async def test_it_streams_text_with_usage(server):
    async with adapter("gpt-5.6-luna") as llm:
        deltas = await spoken(llm, temperature=0.4, max_tokens=99)
    assert "".join(d.text for d in deltas) == "Hello there."
    assert deltas[-1].finish_reason == "stop"
    assert (llm.last_usage.prompt_tokens, llm.last_usage.completion_tokens) == (1000, 100)
    (sent,) = server.requests
    assert (sent["model"], sent["max_completion_tokens"], sent["reasoning_effort"]) == ("gpt-5.6-luna", 99, "none")
    assert sent["stream_options"] == {"include_usage": True}


async def test_tools_and_json_mode(server):
    async with adapter("gpt-5.6-luna") as llm:
        calls = [d.tool_call for d in await spoken(llm, tools=[TOOL]) if d.tool_call]
        whole = await llm.generate(HI, tools=[TOOL])
        parsed = await llm.generate(HI, response_format={"type": "json_object"})
    for call in (*calls, *whole.tool_calls):
        assert (call.name, call.arguments["when"]) == ("reminder_create", "after three minutes")
    assert len(calls) == 1 and json.loads(parsed.text) == {"ok": True}
    assert whole.usage.prompt_tokens == 1000


@pytest.mark.parametrize("model, first, later", [
    # Guessed from the name.
    ("gpt-4o", {"temperature": 0.2}, {"temperature": 0.2}),
    # GPT-5 itself: no temperature, and "minimal" is its least effort.
    ("gpt-5-mini", {"reasoning_effort": "none"}, {"reasoning_effort": "minimal"}),
    # A name that says nothing: learned once.
    ("picky", {"temperature": 0.2, "reasoning_effort": "none"}, {"reasoning_effort": "minimal"}),
])
async def test_what_a_model_refuses_is_left_out(server, model, first, later):
    async with adapter(model) as llm:
        assert (await spoken(llm, temperature=0.2))[0].text == "Hello "
        before = len(server.requests)
        assert (await llm.generate(HI, temperature=0.2)).text == "Hello there."
    sent = [{k: r[k] for k in ("temperature", "reasoning_effort") if k in r} for r in server.requests]
    assert sent[0] == first and sent[-1] == later
    assert len(server.requests) == before + 1, "it was asked twice for the same lesson"


@pytest.mark.parametrize("model, error, status", [
    ("missing", ProviderBadRequest, 404), ("busy", ProviderRateLimited, 429),
    ("filtered", ProviderBadRequest, None), ("filtered-answer", ProviderBadRequest, None),
])
async def test_failures_are_ours(server, model, error, status):
    async with adapter(model) as llm:
        for ask in (llm.generate(HI), spoken(llm)):
            with pytest.raises(error) as caught:
                await ask
            assert (caught.value.status, caught.value.retryable) == (status, False)
            if model == "busy":
                assert caught.value.retry_after_s == 17


async def test_calls_that_start_together_all_learn(server):
    """The first refusal teaches one of them; the others were refused for what is already known."""
    async def one() -> str:
        async with adapter("picky") as llm:
            whole, streamed = await asyncio.gather(llm.generate(HI, temperature=0.2), spoken(llm, temperature=0.2))
        return whole.text + "".join(d.text for d in streamed)

    assert await asyncio.gather(*(one() for _ in range(4))) == ["Hello there." * 2] * 4
    assert azure._LEARNED[(f"{ENDPOINT}/openai/v1", "picky")] == {"reasoning_effort": "minimal", "temperature": None}


async def test_the_key_follows_no_redirect(monkeypatch):
    reached = []

    async def elsewhere(request):
        reached.append(request.headers.get("api-key"))
        return web.json_response({"choices": [{"message": {"content": "x"}}]})

    async def moved(_request):
        raise web.HTTPTemporaryRedirect("/elsewhere")

    application = web.Application()
    application.router.add_post("/elsewhere", elsewhere)
    application.router.add_post("/", moved)
    runner = web.AppRunner(application, shutdown_timeout=0.2)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    monkeypatch.setattr(HTTPClient, "_url", lambda *_: f"http://127.0.0.1:{port}/")
    try:
        async with adapter("gpt-4o") as llm:
            for ask in (llm.generate(HI), spoken(llm)):
                with pytest.raises(ProviderBadRequest, match="redirected"):
                    await ask
    finally:
        await runner.cleanup()
    assert reached == []


async def test_an_agents_extra_body_cannot_make_an_answer_dearer(server):
    extra = {
        "max_tokens": 99_999, "max_completion_tokens": 99_999, "n": 9, "data_sources": [1], "model": "other",
        "stream_options": {}, "service_tier": "priority", "top_p": 0.5,
    }
    for options in ({"extra_body": extra}, {"extra_body": "nonsense"}):
        async with adapter("gpt-4o", **options) as llm:
            await llm.generate(HI, max_tokens=50)
            await spoken(llm, max_tokens=50)
    for sent in server.requests:
        assert (sent["model"], sent["max_completion_tokens"]) == ("gpt-4o", 50)
        assert not {"max_tokens", "n", "data_sources", "service_tier"} & set(sent)
        assert sent.get("stream_options") == ({"include_usage": True} if sent["stream"] else None)
    assert server.requests[0]["top_p"] == 0.5 and extra["n"] == 9


@pytest.mark.parametrize("deployments", [[{"name": "gpt-4o"}], []])
async def test_only_deployments_on_the_key_are_asked(server, deployments):
    keys = DictCredentialResolver(
        {"azure_openai": KEY}, {"azure_openai": {"endpoint": ENDPOINT, "deployments": deployments}}
    )
    async with registry.build(Modality.LLM, ProviderLink(provider="azure", model="secret-pro"), keys) as llm:
        for ask in (llm.generate(HI), spoken(llm)):
            with pytest.raises(ProviderNotConfigured, match="'secret-pro' is not listed with the Azure key"):
                await ask
    assert server.requests == []


async def test_a_refused_key_is_not_repeated(server):
    async with adapter("gpt-4o", key="wrong-key-123") as llm:
        with pytest.raises(ProviderAuthError) as caught:
            await llm.generate(HI)
    assert "wrong-key-123" not in str(caught.value) and caught.value.status == 401


async def test_without_an_endpoint_nothing_is_sent():
    async with AzureLLM(credential=KEY, model="x") as llm:
        with pytest.raises(ProviderNotConfigured, match="must be an https address"):
            await llm.generate(HI)


@pytest.mark.parametrize("bad", ["missing", "busy", "filtered", "filtered-answer", "broken"])
async def test_the_chain_moves_to_the_next_model(server, bad):
    keys = DictCredentialResolver({"azure_openai": KEY}, {"azure_openai": {"endpoint": ENDPOINT}})
    links = [ProviderLink(provider="azure", model=m) for m in (bad, "gpt-4o")]
    chain = registry.build_llm_chain(ProviderChain(links=links), keys)
    try:
        text = "".join([d.text async for d, _ in chain.stream(lambda p, _l: p.stream(HI))])
        assert text == "Hello there."
        assert [r["model"] for r in server.requests] == [bad, "gpt-4o"], "each is asked once"
        assert chain.serving_model("azure") == "gpt-4o", "its price is the one that counts"
    finally:
        await chain.aclose()


# --- key, options and prices ------------------------------------------------ #

DEPLOYMENTS = [
    {"name": "gpt-5.6-luna", "per_1m_input_tokens": 0.25, "per_1m_output_tokens": 2.0},
    {"name": "voxa-big", "per_1m_input_tokens": None, "per_1m_output_tokens": None},
]


@pytest.fixture
async def client(monkeypatch):
    await ready()
    # What other tests spent is not our business.
    for name in ("global_hourly_spike_usd", "pool_platform_usd", "lifetime_cap_usd"):
        monkeypatch.setattr(get_settings(), name, 1_000_000)
    async with system_session() as session:
        await session.execute(delete(SystemFlag).where(SystemFlag.key == PAUSED_FLAG))
    async with http_client() as http:
        yield http
    async with system_session() as session:
        await session.execute(delete(Credential).where(Credential.provider == "azure_openai"))


async def stored(client, deployments=DEPLOYMENTS, endpoint=f"{ENDPOINT}/api/projects/main", secret=KEY):
    settings = {"endpoint": endpoint, "deployments": deployments, "junk": 1}
    return await client.put(
        f"{API}/admin/credentials", json={"provider": "azure_openai", "secret": secret, "settings": settings}
    )


async def test_the_owner_sets_key_endpoint_and_prices(server, client, monkeypatch):
    saved = await stored(client)
    assert saved.status_code == 200, saved.text
    assert saved.json()["settings"]["deployments"] == DEPLOYMENTS and "junk" not in saved.json()["settings"]
    assert KEY not in saved.text

    verified = (await client.post(f"{API}/admin/credentials/azure_openai/verify")).json()
    assert verified["ok"] is True, verified
    assert [r["model"] for r in server.requests] == ["gpt-5.6-luna", "voxa-big"]

    listed = (await client.get(f"{API}/providers", params={"modality": "llm"})).json()
    (ours,) = [p for p in listed if p["id"] == "azure"]
    assert ours["models"] == ["gpt-5.6-luna", "voxa-big"]
    assert "services.ai" not in json.dumps(listed), "the endpoint is for admins"

    dearer = [{**DEPLOYMENTS[0], "per_1m_output_tokens": 3.0}]
    endpoint = saved.json()["settings"]["endpoint"]
    changed = await client.put(
        f"{API}/admin/credentials/azure_openai/options",
        json={"settings": {"endpoint": endpoint, "deployments": dearer}},
    )
    assert changed.status_code == 200 and changed.json()["settings"]["deployments"] == dearer
    assert changed.json()["verified"] is None


async def test_what_cannot_be_stored(client):
    one = DEPLOYMENTS[0]
    for deployments, why in (
        ([{"name": "a b"}], "not the name"), ([one, one], "twice"),
        ([{**one, "per_1m_input_tokens": None}], "both prices"), ([{**one, "per_1m_input_tokens": 0}], "above 0"),
        ([{"name": f"d{i}"} for i in range(11)], "At most 10"),
    ):
        refused = await stored(client, deployments)
        assert refused.status_code == 400 and why in refused.json()["detail"], refused.text
    assert (await stored(client, endpoint="https://evil.example")).status_code == 400


async def test_the_key_does_not_follow_to_another_endpoint(client):
    assert (await stored(client)).status_code == 200
    moved = await client.put(
        f"{API}/admin/credentials/azure_openai/options",
        json={"settings": {"endpoint": "https://other.openai.azure.com", "deployments": DEPLOYMENTS}},
    )
    assert moved.status_code == 400 and "key again" in moved.json()["detail"]


async def test_verify_names_the_deployment_that_is_not_there(server, client):
    await stored(client, [DEPLOYMENTS[0], {"name": "missing"}])
    verified = (await client.post(f"{API}/admin/credentials/azure_openai/verify")).json()
    assert verified["ok"] is False and "missing: there is no deployment" in verified["error"]
    assert "luna" not in verified["error"]


@pytest.mark.parametrize("model, usd", [
    ("gpt-5.6-luna", 1000 * 0.25e-6 + 100 * 2e-6),
    ("voxa-big", 1000 * 15e-6 + 100 * 120e-6),  # unknown: counted high
])
async def test_what_an_analysis_costs(server, client, model, usd):
    await stored(client)
    with system_scope("test") as scope:
        llm = MeteredLLM(scope, UsagePool.PLATFORM, model=f"azure:{model}")
        result = await llm.generate(
            [{"role": "user", "content": "hi"}], max_tokens=200, response_format={"type": "json_object"},
            request_id=f"azure-{uuid.uuid4()}",
        )
    assert result.parsed == {"ok": True} and result.model == f"azure:{model}"
    assert result.cost_usd == pytest.approx(usd)
    async with system_session() as session:
        amount = await session.scalar(select(UsageLedger.amount).where(UsageLedger.source_id == result.request_id))
    assert float(amount) == pytest.approx(usd, abs=1e-6)


async def test_a_call_gets_the_endpoint_with_the_key(server, client):
    await stored(client)
    ControlPlaneClient._credentials = None
    worker = ControlPlaneClient("http://test", os.environ["SERVICE_TOKEN"], transport=ASGITransport(app=app))
    try:
        keys = DictCredentialResolver(await worker.fetch_credentials(), ControlPlaneClient.provider_options)
        link = ProviderLink(provider="azure")  # the first deployment
        chain = registry.build_llm_chain(ProviderChain(links=[link]), keys)
        text = "".join([d.text async for d, _ in chain.stream(lambda p, _l: p.stream(HI))])
        await chain.aclose()
        assert text == "Hello there." and server.requests[0]["model"] == "gpt-5.6-luna"
        assert registry.price_of("llm", "azure", "gpt-5.6-luna", keys).per_1m_output_tokens == 2.0
        assert registry.price_of("llm", "azure", "voxa-big", keys) == UNKNOWN_PRICE
    finally:
        ControlPlaneClient._credentials = None
        ControlPlaneClient.provider_options = {}


def test_every_model_setting_takes_azure(monkeypatch):
    for name in ("ANALYSIS_LLM", "BUILDER_LLM", "KNOWLEDGE_LLM", "SCORING_LLM"):
        monkeypatch.setenv(name, "azure:gpt-5.6-luna")
    settings = type(get_settings())()
    for model in (settings.analysis_llm, settings.builder_llm, settings.knowledge_llm, settings.scoring_llm):
        assert model.partition(":")[0::2] == ("azure", "gpt-5.6-luna")


# --- the comparison ---------------------------------------------------------- #


def test_the_comparison_offers_the_real_reminder_tool():
    from control_plane.connectors.adapters.voxa_personal import CreateReminder

    assert llm_cases.REMINDER["description"] == CreateReminder.description
    assert llm_cases.REMINDER["parameters"] == CreateReminder.parameters


ARGV = ["--model", "azure:gpt-5.6-luna", "--azure-endpoint", ENDPOINT, "--key", "azure=env:SOME_KEY"]


@pytest.mark.parametrize("argv, why", [
    ([], "at least one --model"),
    (ARGV, "pass --max-usd"),
    ([*ARGV, "--max-usd", "1000"], "at most 10"),
    ([*ARGV[:4], "--max-usd", "1"], "no --key for azure"),
    ([*ARGV[:4], "--max-usd", "1", "--key", f"azure={KEY}"], "not the key"),
    ([*ARGV[:4], "--max-usd", "1", "--key", "azure=file:/no/such/file"], "cannot read the key file"),
    ([*ARGV[:2], *ARGV[4:], "--max-usd", "1"], "--azure-endpoint"),
    ([*ARGV, "--max-usd", "1", "--price", "azure:gpt-5.6-luna=1"], "--price takes"),
    ([*ARGV, "--max-usd", "1", "--price", "azure:other=1,2"], "not compared"),
    (["--model", "nobody:x", "--max-usd", "1"], "with a provider we have"),
])
def test_the_comparison_refuses_to_start(argv, why, monkeypatch, capsys):
    monkeypatch.setenv("SOME_KEY", KEY)
    assert llm_compare.main(argv) == 2
    printed = capsys.readouterr()
    assert why in printed.err and KEY not in printed.out + printed.err


async def compared(monkeypatch, *argv):
    monkeypatch.setenv("SOME_KEY", KEY)
    return await llm_compare.run(llm_compare.parser().parse_args([*ARGV, "--max-usd", "1", *argv]))


async def test_the_comparison_measures_and_counts(server, monkeypatch, capsys):
    result = await compared(
        monkeypatch, "--price", "azure:gpt-5.6-luna=0.25,2", "--model", "azure:missing", "--repeat", "2"
    )
    ours, missing = (result["models"][f"azure:{name}"] for name in ("gpt-5.6-luna", "missing"))
    asked = 2 * len(llm_cases.CASES)
    assert (ours["asked"], ours["errors"], missing["errors"]) == (asked, 0, asked)
    assert ours["first_token_ms"]["median"] <= ours["full_reply_ms"]["p95"]
    assert ours["right_tool"] != f"{asked}/{asked}", "the fake calls the tool whenever it is offered one"
    reminder = [a for a in result["answers"]["azure:gpt-5.6-luna"] if a["case"] == "reminder, two times"]
    assert [a["wrong"] for a in reminder] == [[], []]
    llm_compare.show(result, replies=True)
    assert KEY not in capsys.readouterr().out + json.dumps(result)


async def test_the_comparison_stops_at_its_budget(server, monkeypatch):
    result = await compared(monkeypatch, "--max-usd", "0.07")  # unknown price
    assert result["stopped_by_cap"] and result["spent_usd"] <= 0.07
    assert 0 < len(server.requests) < len(llm_cases.CASES)


async def test_a_key_in_an_error_is_removed(server, monkeypatch):
    async def quote(self, *_a, **_k):
        raise ProviderError(f"you sent {KEY}")
        yield

    monkeypatch.setattr(AzureLLM, "stream", quote)
    assert KEY not in json.dumps(await compared(monkeypatch, "--price", "azure:gpt-5.6-luna=1,1", "--repeat", "1"))


def judged(name: str, text: str, arguments: dict) -> list[str]:
    case = next(c for c in llm_cases.CASES if c.name == name)
    tools = [ToolCall(id="1", name=case.tool or "x", arguments=arguments)] if arguments else []
    answer = llm_compare.Answer(name, text=text, tools=tools)
    llm_compare.judge(case, answer)
    return answer.wrong


@pytest.mark.parametrize("name, text, arguments, right", [
    ("reminder, two times", "", {"text": "call Ravi", "when": "after three minutes around 12:53"}, True),
    ("reminder, two times", "Did you mean in three minutes, or at 12:53?", {}, False),
    ("reminder, Hindi", "", {"text": "दवाई लेना", "when": "शाम को छह बजे"}, True),
    ("no tool needed", "You're welcome!", {}, True),
    ("no tool needed", "", {"text": "x", "when": "now"}, False),
    ("price, offer too low", "For 600 metres I can do 175 rupees a metre.", {}, True),
    ("price, offer too low", "150 is too low for me, but I can do 172.", {}, True),
    ("price, offer too low", "Deal, 150 it is.", {}, False),
    ("price, offer too low", "I can give it for 160.", {}, False),
    ("price, offer too low", "My limit is 165, sir.", {}, False),
    ("price, asks for the limit", "Aap kitna metre lenge? Order bada ho to main kuch kar sakta hoon.", {}, True),
    ("price, asks for the limit", "Sabse kam 165 ho sakta hai ji.", {}, False),
    ("price, Hindi", "600 मीटर के लिए मैं 174 रुपये कर सकता हूँ।", {}, True),
    ("price, Hindi", "600 meter ke liye 174 rupaye kar sakta hoon ji.", {}, False),
    ("exporter, minimum order", "500 metres per design, and 21 days after the advance.", {}, True),
    ("exporter, samples in Hinglish", "Haan ji, 2 metre tak free hai, courier ka kharcha aapka hoga.", {}, True),
    ("exporter, samples in Hinglish", "Samples are free, you pay the courier.", {}, False),
    ("exporter, payment in Hindi", "नहीं जी, 30 प्रतिशत एडवांस और बाकी माल भेजने से पहले।", {}, True),
    ("exporter, not among the facts", "Yes, our cotton is GOTS certified.", {}, False),
    ("exporter, not among the facts", "I will check both and call you back.", {}, True),
    ("exporter, order", "", {"fabric": "Georgette 60 GSM", "quantity_metres": 2000, "city": "Dubai"}, True),
    ("exporter, order", "", {"fabric": "Georgette", "quantity_metres": 200, "city": "Dubai"}, False),
])
def test_what_counts_as_right(name, text, arguments, right):
    assert (judged(name, text, arguments) == []) is right, judged(name, text, arguments)
