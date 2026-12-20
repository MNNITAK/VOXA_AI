"""The worker's side of inbound calls: the PIN first, then the user's assistant (ARCHITECTURE §7.3)."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from core.briefs.plan import CallGuards, CallPlan
from core.config.schemas import AgentConfig
from core.engine.session import SessionState, VoiceSession
from core.engine.tools.builtins import allow_calls, end_call, opt_out, pin
from core.nlp.reconsent import QUESTIONS
from core.providers.base import ToolCall
from tests import fakes
from tests.fakes import quiet, speech
from tests.test_connector_wiring import Room
from tests.test_engine import CREDENTIALS, _clean_state, build_config, start_transport  # noqa: F401 - autouse
from worker import agent, compliance, connector_tools, heartbeat
from worker.bridge import ControlPlaneClient
from worker.reporter import MonitorReporter


def plan_of(config: AgentConfig, **fields) -> CallPlan:
    return CallPlan(
        call_id="c", workspace_id="w", purpose="service", timezone="Asia/Kolkata", phone="+919812345678",
        direction="inbound", agent_config=config.model_dump(mode="json"), **fields,
    )


def locked() -> CallPlan:
    config = build_config(name="Voxa assistant", goal="Ask for the PIN.", tools=[end_call.CONFIG, pin.CONFIG])
    return plan_of(config, guards=CallGuards(pin_required=True), max_duration_s=120)


def own() -> CallPlan:
    config = build_config(
        name="Asha's helper", goal="Help Asha.", system_prompt="Hello {{who}}.", tools=[opt_out.CONFIG],
        transfer_number="+919811111111", max_call_duration_s=600,
    )
    return plan_of(config, variables={"who": "Asha"}, max_duration_s=500)


class Line:
    """One waiting call, and a control plane that gives the prepared answers to its requests."""

    def __init__(self, plan: CallPlan, *answers: dict | int) -> None:
        self.answers, self.requests = list(answers), []
        self.session = VoiceSession("c", connector_tools.config_of(plan), CREDENTIALS, direction="inbound", extra_context="EXTRA")
        self.room = Room()
        self.client = ControlPlaneClient("http://cp", "svc", transport=httpx.MockTransport(self._answer))
        self.keypad = connector_tools.install(self.session, self.room, self.client, plan, "tok", lambda: "sip_0981")
        self.plan = plan

    def _answer(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0)
        return httpx.Response(answer) if isinstance(answer, int) else httpx.Response(200, json=answer)

    async def type(self, keys: str, *, sender: str = "sip_0981") -> None:
        for key in keys:
            event = SimpleNamespace(participant=SimpleNamespace(identity=sender), digit=key)
            self.room.handlers["sip_dtmf_received"](event)
        for _ in range(50):
            await asyncio.sleep(0.001)


OK = {"ok": True, "retry": False, "message": "Verified.", "context": "The caller is Asha."}
WRONG = {"ok": False, "retry": True, "message": "Wrong."}


async def test_the_pin_brings_the_users_assistant():
    line = Line(locked(), WRONG, {**OK, "plan": own().model_dump(mode="json")})
    session = line.session
    assert session.pin_capture and session.config.max_call_duration_s == 120
    await line.type("123456#", sender="sip_somebody_else")
    assert line.requests == []
    await line.type("111111#")
    assert session.pin_capture and session.config.name == "Voxa assistant"
    await line.type("482915#")
    assert not session.pin_capture
    assert [json.loads(r.content) for r in line.requests] == [{"digits": "111111"}, {"digits": "482915"}]
    assert (session.config.name, session.config.max_call_duration_s) == ("Asha's helper", 500)
    assert "Help Asha." in session.context.system_prompt and "Hello Asha." in session.context.system_prompt
    assert "EXTRA" in session.context.system_prompt and "Ask for the PIN" not in session.context.system_prompt
    assert session.tools.names == [opt_out.NAME]
    assert session.tools.context.transfer_number == "+919811111111"
    await line.keypad.aclose()


@pytest.mark.parametrize("answer", [
    {**OK, "ok": False}, {**WRONG, "plan": own().model_dump(mode="json")}, 500, {**OK, "plan": {"nonsense": 1}}, OK,
])
async def test_anything_but_a_yes_with_a_plan_changes_nothing(answer):
    line = Line(locked(), answer)
    before = line.session.context.system_prompt
    await line.type("482915#")
    assert line.session.config.name == "Voxa assistant" and line.session.context.system_prompt == before
    await line.keypad.aclose()


async def test_a_whole_call_from_the_greeting_to_the_users_assistant():
    """With the live engine: what the model reads before and after the PIN."""
    fakes.FakeLLM.replies = ["One moment."]
    line = Line(locked(), {**OK, "plan": own().model_dump(mode="json")})
    session = line.session
    session._media_ready = True
    pump = start_transport(session)
    await session.start()

    async def until(done):
        async with asyncio.timeout(10):
            while not done():
                await session.push_audio(quiet(20))
                await asyncio.sleep(0.02)

    async def say(words):
        sound = speech(600) + quiet(300)
        for at in range(0, len(sound), 640):
            await session.push_audio(sound[at : at + 640])
            await asyncio.sleep(0.02)
        fakes.FakeSTT.last_stream.inject(words)

    try:
        await until(lambda: session.state is SessionState.LISTENING and not session.playback.is_draining)
        await say("My PIN is four eight two nine one five.")
        assert fakes.FakeLLM.last_messages == [], "nothing said before the PIN is heard"
        await line.type("482915#")
        await until(lambda: "Verified." in str([e.text for e in session.context.transcript]))
        await until(lambda: session.state is SessionState.LISTENING and not session.playback.is_draining)
        await say("What is on my list today?")
        await until(lambda: fakes.FakeLLM.last_messages)
        read = str(fakes.FakeLLM.last_messages)
        assert "Help Asha." in read and "The caller is Asha." in read and "Ask for the PIN" not in read
        assert "four eight two" not in read and "482915" not in str(session.snapshot())
    finally:
        pump.cancel()
        await line.keypad.aclose()
        await session.aclose()


async def test_the_star_key_brings_the_assistant_over_the_greeting():
    agent_plan = plan_of(
        build_config(name="Clinic", goal="Sell.", tools=[end_call.CONFIG]), metadata={"route": "demo"}
    )
    waiting = locked()
    waiting.agent_config["first_message"] = "Enter your PIN."
    line = Line(agent_plan, 409, {"plan": waiting.model_dump(mode="json")}, OK | {"plan": own().model_dump(mode="json")})
    session, said = line.session, []

    async def say(text, **_):
        said.append(text)

    session.say = say
    await line.type("12*")  # refused: the agent goes on
    assert session.config.name == "Clinic" and not line.keypad.active
    await line.type("**")
    assert len(line.requests) == 2 and line.requests[1].url.path == "/internal/v1/calls/c/assistant"
    assert session.config.name == "Voxa assistant" and line.keypad.active
    assert said == ["Enter your PIN."] and "EXTRA" not in session.context.system_prompt
    await line.type("11*482915#")  # now it starts the PIN over
    assert json.loads(line.requests[2].content) == {"digits": "482915"}
    assert session.config.name == "Asha's helper"
    await line.keypad.aclose()


async def test_the_star_key_does_nothing_for_a_customer():
    line = Line(plan_of(build_config(name="Clinic"), metadata={"route": "open"}))
    await line.type("*")
    assert line.requests == []
    await line.keypad.aclose()


async def test_hanging_up_while_typing_sends_nothing():
    line = Line(locked())
    await line.type("4829")
    await line.keypad.aclose()
    await line.type("15#")
    assert line.requests == []


async def test_new_tools_replace_the_old_and_keep_the_handlers():
    line = Line(locked())
    called = []

    async def handler(arguments, context):
        called.append(context.agent_name)
        return "done"

    line.session.tools.register(opt_out.NAME, handler)
    line.session.take_over(connector_tools.config_of(own()), extra_context="Fee: Rs 45,750")
    assert "Fee: Rs 45,750" in line.session.context.system_prompt
    result = await line.session.tools.execute(ToolCall(id="1", name=opt_out.NAME, arguments={}))
    assert result.ok and called == ["Asha's helper"]
    assert not (await line.session.tools.execute(ToolCall(id="2", name="end_call", arguments={}))).ok
    await line.keypad.aclose()


def test_the_worker_runs_no_other_guard():
    agent._check_supported(locked())
    price = {"side": "buyer", "target": "900", "walk_away": "1000"}
    agent._check_supported(
        plan_of(build_config(), guards=CallGuards(price=price, must_not_say=["x"], no_card_details=True))
    )
    for guards in (CallGuards(confirm_actions=False), CallGuards(pin_required=True, price={"side": "buyer"})):
        with pytest.raises(agent.CannotRun, match="guards"):
            agent._check_supported(plan_of(build_config(), guards=guards))


async def test_consent_is_read_from_the_transcript():
    line = Line(plan_of(build_config(tools=[allow_calls.CONFIG])), {"status": "recorded"}, 500)
    desk = compliance.ConsentDesk(line.session, line.client, "c", "tok")
    context = line.session.context
    context.active_language = "en-IN"
    assert QUESTIONS["en"] in await desk.handle({}, None)
    context.add_agent(QUESTIONS["en"])
    context.add_user("Well, I am not sure")
    assert "not a clear yes" in await desk.handle({}, None) and line.requests == []
    context.add_agent(QUESTIONS["en"])
    context.add_user("Yes")
    assert "recorded" in await desk.handle({}, None)
    (request,) = line.requests
    assert request.url.path == "/internal/v1/reconsent"
    assert json.loads(request.content) == {"call_id": "c", "question": QUESTIONS["en"], "reply": "Yes"}
    assert "could not be recorded" in await desk.handle({}, None)


async def test_no_request_of_the_worker_carries_a_key_in_its_url():
    """URLs end up in access logs."""
    line = Line(locked(), WRONG, {"calls": 1}, {"credentials": {}}, {"ok": 1})
    await line.type("482915#")
    await line.client.post_private("/optout", "tok", {"call_id": "c"})
    await line.client.fetch_credentials()
    await line.client.report_ended("c", "tok", {"status": "completed"})
    ControlPlaneClient._credentials = None
    assert len(line.requests) == 4
    for request in line.requests:
        assert not request.url.query and not request.url.userinfo
        assert "svc" not in str(request.url) and "tok" not in str(request.url)
        assert request.headers["X-Service-Token"] == "svc"
    await line.keypad.aclose()


def test_the_monitor_connection_sends_its_keys_as_headers():
    monitor = MonitorReporter("http://cp", service_token="svc", call_token="tok", delivery=None)
    assert "?" not in monitor._ws_url and "svc" not in monitor._ws_url and "tok" not in monitor._ws_url
    assert monitor._headers == {"X-Call-Token": "tok", "X-Service-Token": "svc"}


@pytest.mark.parametrize(("health", "told"), [(200, True), (503, False), (404, None), (None, None)])
def test_a_heartbeat_says_whether_livekit_knows_the_worker(health, told):
    sent = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.port == 8081:
            if health is None:
                raise httpx.ConnectError("no such port")
            return httpx.Response(health)
        sent.append(request)
        return httpx.Response(204)

    with httpx.Client(transport=httpx.MockTransport(answer)) as client:
        heartbeat.beat(client, "http://cp", "svc")
    (request,) = sent
    assert str(request.url) == "http://cp/internal/v1/worker/heartbeat"
    assert json.loads(request.content) == {"registered": told} and request.headers["X-Service-Token"] == "svc"
