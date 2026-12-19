"""Connector tools from the plan to the caller's ear: compilation, worker client, session wiring."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from control_plane.connectors import compile as compiler
from control_plane.connectors import registry
from control_plane.db.models import Call
from tests.db import system_session
from control_plane.security.pin import hash_pin
from core.briefs.plan import CallPlan
from core.config.schemas import AgentConfig, ToolConfig
from core.engine.events import EventBus, EventType
from core.engine.session import SessionState
from core.engine.tools import ToolExecutionContext, ToolRegistry
from core.nlp.affirm import classify
from tests.connector_kit import add_account, new_call, new_person
from worker import connector_tools
from worker.bridge import QUICK_TIMEOUT_S, TOOL_TIMEOUT_S, ControlPlaneClient, ControlPlaneError

# --------------------------------------------------------------------------- #
#  Compiling the plan
# --------------------------------------------------------------------------- #


#: Every workspace has them, so they say nothing about the accounts tested here.
OURS = {t.name for c in registry.CONNECTORS.values() if c.internal and c.built for t in c().tools()}


async def _compiled(person, config=None, **call) -> list[dict]:
    call_id, _ = await new_call(person, **call)
    async with system_session() as session:
        configs = await compiler.tool_configs(
            session, await session.get(Call, call_id), config or AgentConfig(name="A")
        )
    return [c for c in configs if c["name"] not in OURS]


async def test_a_plan_offers_only_what_the_person_on_the_call_may_use():
    person, other = await new_person(pin_hash=hash_pin("482913")), await new_person()
    await add_account(person, "weather")
    await add_account(person, "telegram", auth_kind="link_code", credentials={"chat_id": 4711})
    await add_account(person, "sheets", auth_kind="oauth", status="pending")
    await add_account(other, "spotify", auth_kind="oauth")

    everything = await _compiled(person)
    owner = [c for c in everything if c["name"] not in OURS]
    assert len(everything) - len(owner) == len(OURS)
    assert [c["name"] for c in owner] == [
        "telegram.send_message", "weather.forecast", "confirm_action", "request_pin",
    ]
    send = owner[0]
    assert send["kind"] == "connector" and send["connector_tool"] == send["name"]
    assert send["json_schema"]["properties"]["text"]["maxLength"] == 500
    assert "4711" not in json.dumps(owner)  # no credential reaches the plan

    assert await _compiled(person, principal="third_party") == []  # nothing until the owner says so
    chosen = AgentConfig(name="A", third_party_tools=["weather.forecast", "telegram.send_message"])
    stranger = await _compiled(person, chosen, principal="third_party")
    assert [c["name"] for c in stranger] == ["weather.forecast"]
    assert await _compiled(await new_person(), principal="unknown") == []


async def test_every_connector_tool_outlasts_a_confirmation():
    """A model that repeats the tool instead of calling confirm_action makes it check and send."""
    person = await new_person()
    await add_account(person, "telegram", auth_kind="link_code", credentials={"chat_id": 1})
    tools = [c for c in await _compiled(person) if c["kind"] == "connector"]
    assert "telegram.send_message" in {c["name"] for c in tools}
    assert all(c["timeout_ms"] / 1000 > QUICK_TIMEOUT_S + TOOL_TIMEOUT_S for c in tools)


async def test_an_agent_offers_sheet_rows_to_others_only_if_it_was_allowed_to():
    person = await new_person()
    await add_account(person, "sheets", auth_kind="oauth")
    allowed = AgentConfig(name="A", third_party_tools=["sheets.append_row"])
    assert await _compiled(person, principal="third_party") == []
    offered = await _compiled(person, allowed, principal="third_party")
    assert [c["name"] for c in offered] == ["sheets.append_row", "confirm_action"]


async def test_a_compile_error_costs_the_tools_not_the_call(monkeypatch):
    person = await new_person()
    await add_account(person, "weather")
    call_id, _ = await new_call(person)

    async def broken(session, call, config):
        raise RuntimeError("boom")

    monkeypatch.setattr(compiler, "tool_configs", broken)
    monkeypatch.setattr(compiler, "ENGINE_READY", True)
    config = AgentConfig(name="A")
    async with system_session() as session:
        assert await compiler.with_connector_tools(session, await session.get(Call, call_id), config) is config


@pytest.mark.skipif(not compiler.ENGINE_READY, reason="needs the engine's connector ToolConfig fields (W0-4)")
async def test_the_stored_plan_carries_connector_tools():
    from control_plane.services.plans import attach_plan

    person = await new_person()
    await add_account(person, "telegram", auth_kind="link_code", credentials={"chat_id": 1})
    call_id, _ = await new_call(person)
    async with system_session() as session:
        call = await session.get(Call, call_id)
        await attach_plan(session, call, AgentConfig(name="A"))
        config = AgentConfig.model_validate(call.call_metadata["plan"]["agent_config"])
    offered = {t.name for t in config.tools}
    assert {"telegram.send_message", "confirm_action"} <= offered
    schemas = ToolRegistry(config.tools, ToolExecutionContext(call_id="c")).schemas()
    assert len(schemas) >= 2


async def test_connector_tools_are_added_to_the_config_that_will_run(monkeypatch):
    """After ``runnable_config``, which drops webhook tools the workspace may not run."""
    from control_plane.services import plans

    seen = []

    async def add(session, call, config):
        seen.append([t.name for t in config.tools])
        return config

    monkeypatch.setattr(plans, "with_connector_tools", add)
    person = await new_person()
    call_id, _ = await new_call(person)
    config = AgentConfig(name="A", tools=[ToolConfig(kind="webhook", name="crm", description="d", url="https://x.example")])
    async with system_session() as session:
        await plans.attach_plan(session, await session.get(Call, call_id), config)
    assert seen == [[]]


# --------------------------------------------------------------------------- #
#  The worker
# --------------------------------------------------------------------------- #


async def test_worker_errors_never_quote_the_exchange():
    def handler(request):
        return httpx.Response(409, text=request.content.decode())

    client = ControlPlaneClient("http://cp", "svc", transport=httpx.MockTransport(handler))
    with pytest.raises(ControlPlaneError) as refused:
        await connector_tools.CallTools(client, "c1", "tok").submit_pin("482913")
    assert refused.value.status == 409 and "482913" not in str(refused.value)


class FakeSession:
    """The parts of a W0-4 ``VoiceSession`` that the wiring uses."""

    def __init__(self):
        self.state = SessionState.THINKING
        self.playback = SimpleNamespace(is_draining=False)
        self.turn_detector = SimpleNamespace(has_pending_text=False)
        self.events = EventBus("c1")
        self.tools = ToolRegistry([], ToolExecutionContext(call_id="c1"))
        self.captures, self.notes, self.spoken = [], [], []
        self.plays = True

    def set_pin_capture(self, enabled):
        self.captures.append(enabled)

    def add_system_note(self, text):
        self.notes.append(text)

    async def say(self, text, *, interruptible=True, delivered_event=None):
        assert self.state is SessionState.LISTENING and interruptible is False
        self.spoken.append(text)
        self.events.emit(EventType.AGENT_SPEECH_STARTED)
        if delivered_event and self.plays:
            asyncio.get_running_loop().call_later(0.05, self.events.emit, delivered_event)

    def caller_starts(self):
        self.events.emit(EventType.USER_SPEECH_STARTED)

    def caller_heard(self, text):
        self.events.emit(EventType.USER_TRANSCRIPT_FINAL, text=text)
        self.events.emit(EventType.TURN_COMPLETED, text=text)


class Room:
    def __init__(self):
        self.handlers = {}

    def on(self, event, handler):
        self.handlers[event] = handler

    def press(self, keys, identity):
        for key in keys:
            self.handlers["sip_dtmf_received"](
                SimpleNamespace(digit=key, participant=SimpleNamespace(identity=identity))
            )


def _install(handler, *, pin_required=False):
    session, room = FakeSession(), Room()
    plan = CallPlan.model_validate(
        {
            "call_id": "c1", "workspace_id": "w", "direction": "inbound", "purpose": "service",
            "timezone": "Asia/Kolkata", "phone": "", "agent_config": {}, "variables": {},
            "max_duration_s": 60, "guards": {"pin_required": pin_required},
        }
    )
    client = ControlPlaneClient("http://cp", "svc", transport=httpx.MockTransport(handler))
    collector = connector_tools.install(session, room, client, plan, "tok", lambda: "caller")
    return session, room, collector


async def test_keypad_digits_go_from_the_caller_to_the_control_plane():
    posted = []

    def handler(request):
        posted.append((request.url.path, json.loads(request.content), request.headers["x-call-token"]))
        return httpx.Response(200, json={"ok": True, "retry": False, "message": "Thank you.", "context": "Asha."})

    session, room, _ = _install(handler, pin_required=True)
    assert session.captures == [True]
    room.press("111111#", "someone-else")
    room.press("482913#", "caller")
    for _ in range(50):
        await asyncio.sleep(0.01)
        if session.notes:
            break
    assert posted == [("/internal/v1/calls/c1/pin", {"digits": "482913"}, "tok")]
    assert session.captures == [True, False] and session.notes == ["Asha."]
    assert session.spoken == []  # waits for the current reply to finish
    session.state = SessionState.LISTENING
    await asyncio.sleep(0.1)
    assert session.spoken == ["Thank you."]


class ControlPlane:
    """Asks to confirm, judges, then runs."""

    def __init__(self):
        self.bodies = []

    def __call__(self, request):
        body = json.loads(request.content)
        self.bodies.append(body)
        if request.url.path.endswith("/confirm"):
            return httpx.Response(200, json={"answer": classify(body["reply"]).value})
        if "confirmation_token" in body:
            return httpx.Response(200, json={"status": "ok", "content": "Sent."})
        return httpx.Response(
            200, json={"status": "confirm", "content": "Not yet.", "readback": "Send it?", "confirmation_token": "t"}
        )


async def _ask(session):
    tool = SimpleNamespace(name="t.send", connector_target="t.send")
    return await session.tools._connector_dispatcher(tool, {"text": "x"}, None)


async def _confirm(session):
    return await session.tools._builtins["confirm_action"]({}, None)


async def test_a_readback_waits_for_the_reply_and_a_yes_runs_the_tool():
    session, _, _ = _install(plane := ControlPlane())
    assert await _ask(session) == "Not yet."
    await asyncio.sleep(0.1)
    assert session.spoken == []
    session.state = SessionState.LISTENING
    session.turn_detector.has_pending_text = True  # the caller is in mid-sentence
    await asyncio.sleep(0.1)
    assert session.spoken == []
    session.turn_detector.has_pending_text = False
    await asyncio.sleep(0.2)
    assert session.spoken == ["Send it?"]
    session.caller_starts()
    await asyncio.sleep(0.2)
    session.caller_heard("haan")
    assert await _confirm(session) == "Sent."
    assert 0 <= plane.bodies[1].pop("waited_s") < 60
    assert plane.bodies[1] == {"call_id": "c1", "confirmation_token": "t", "reply": "haan"}


async def test_a_yes_started_over_the_readback_is_asked_for_again():
    session, _, _ = _install(plane := ControlPlane())
    await _ask(session)
    session.state = SessionState.LISTENING
    while not session.spoken:
        await asyncio.sleep(0.005)
    session.caller_starts()  # before the last word has played
    await asyncio.sleep(0.2)
    # Noise right before a slow transcript arrives does not make it a new sentence.
    session.caller_starts()
    session.caller_heard("yes")
    assert "asked again" in await _confirm(session)
    assert len(plane.bodies) == 1
    await asyncio.sleep(0.2)
    assert session.spoken == ["Send it?"] * 2


async def test_a_cough_after_the_readback_does_not_make_an_early_yes_count():
    session, _, _ = _install(plane := ControlPlane())
    await _ask(session)
    session.state = SessionState.LISTENING
    while not session.spoken:
        await asyncio.sleep(0.005)
    session.caller_starts()  # "haan", over the read-back
    await asyncio.sleep(0.2)
    session.caller_starts()  # a cough, after it
    await asyncio.sleep(0.3)
    session.caller_heard("haan")  # a slow recogniser
    assert "asked again" in await _confirm(session)
    assert len(plane.bodies) == 1


async def test_words_dropped_before_the_readback_do_not_spoil_the_answer():
    """The engine drops an "um" said over a reply without ever finishing the turn."""
    session, _, _ = _install(ControlPlane())
    session.caller_starts()
    session.events.emit(EventType.USER_TRANSCRIPT_FINAL, text="um")
    await _ask(session)
    session.state = SessionState.LISTENING
    await asyncio.sleep(0.2)
    assert session.spoken == ["Send it?"]
    session.caller_starts()
    await asyncio.sleep(0.2)
    session.caller_heard("yes")
    assert await _confirm(session) == "Sent."


async def test_a_readback_that_never_played_is_spoken_again(monkeypatch):
    monkeypatch.setattr(connector_tools, "DELIVERY_GRACE_S", 0.05)
    session, _, _ = _install(plane := ControlPlane())
    session.plays = False
    await _ask(session)
    session.state = SessionState.LISTENING
    await asyncio.sleep(0.05)
    session.caller_starts()
    await asyncio.sleep(0.6)
    assert session.spoken == ["Send it?"] * 3  # then given up
    session.caller_heard("yes")
    assert "Nothing is waiting" in await _confirm(session)
    assert len(plane.bodies) == 1 and session.notes


async def test_nothing_is_spoken_after_the_call():
    session = FakeSession()
    speaker = connector_tools.Speaker(session)
    late = asyncio.create_task(speaker.say("late"))
    session.state = SessionState.ENDED
    await asyncio.wait_for(late, 1)
    assert session.spoken == []


async def test_a_slow_control_plane_is_given_up_on_in_total(monkeypatch):
    """httpx limits each phase; a trickling answer would otherwise outlast the tool."""

    async def slow(request):
        await asyncio.sleep(1)
        return httpx.Response(200, json={})

    client = ControlPlaneClient("http://cp", "svc", transport=httpx.MockTransport(slow))
    with pytest.raises(ControlPlaneError) as gone:
        await client.post_private("/tools/execute", "tok", {}, timeout_s=0.05)
    assert gone.value.sent and gone.value.status is None
