"""Connector tools from the plan to the caller's ear: compilation, worker client, session wiring."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from control_plane.connectors import compile as compiler
from control_plane.db.models import Call
from control_plane.db.session import session_scope
from control_plane.security.pin import hash_pin
from core.briefs.plan import CallPlan
from core.config.enums import Speaker
from core.config.schemas import AgentConfig
from core.engine.context import TranscriptEntry
from core.engine.session import SessionState
from core.engine.tools import ToolExecutionContext, ToolRegistry
from tests.connector_kit import add_account, new_call, new_person
from worker import connector_tools
from worker.bridge import ControlPlaneClient, ControlPlaneError

# --------------------------------------------------------------------------- #
#  Compiling the plan
# --------------------------------------------------------------------------- #


async def _compiled(person, **call) -> list[dict]:
    call_id, _ = await new_call(person, **call)
    async with session_scope() as session:
        return await compiler.tool_configs(session, await session.get(Call, call_id))


async def test_a_plan_offers_only_what_the_person_on_the_call_may_use():
    person, other = await new_person(pin_hash=hash_pin("482913")), await new_person()
    await add_account(person, "weather")
    await add_account(person, "telegram", auth_kind="link_code", credentials={"chat_id": 4711})
    await add_account(person, "sheets", auth_kind="oauth", status="pending")
    await add_account(other, "spotify", auth_kind="oauth")

    owner = await _compiled(person)
    assert [c["name"] for c in owner] == [
        "telegram.send_message", "weather.forecast", "confirm_action", "request_pin",
    ]
    send = owner[0]
    assert send["kind"] == "connector" and send["connector_tool"] == send["name"]
    assert send["json_schema"]["properties"]["text"]["maxLength"] == 500
    assert "4711" not in json.dumps(owner)  # no credential reaches the plan

    stranger = await _compiled(person, principal="third_party")
    assert [c["name"] for c in stranger] == ["weather.forecast"]
    assert await _compiled(await new_person()) == []


async def test_a_compile_error_costs_the_tools_not_the_call(monkeypatch):
    person = await new_person()
    await add_account(person, "weather")
    call_id, _ = await new_call(person)

    async def broken(session, call):
        raise RuntimeError("boom")

    monkeypatch.setattr(compiler, "tool_configs", broken)
    monkeypatch.setattr(compiler, "ENGINE_READY", True)
    config = AgentConfig(name="A")
    async with session_scope() as session:
        assert await compiler.with_connector_tools(session, await session.get(Call, call_id), config) is config


@pytest.mark.skipif(not compiler.ENGINE_READY, reason="needs the engine's connector ToolConfig fields (W0-4)")
async def test_the_stored_plan_carries_connector_tools():
    from control_plane.services.plans import attach_plan

    person = await new_person()
    await add_account(person, "telegram", auth_kind="link_code", credentials={"chat_id": 1})
    call_id, _ = await new_call(person)
    async with session_scope() as session:
        call = await session.get(Call, call_id)
        await attach_plan(session, call, AgentConfig(name="A"))
        config = AgentConfig.model_validate(call.call_metadata["plan"]["agent_config"])
    offered = {t.name for t in config.tools}
    assert {"telegram.send_message", "confirm_action"} <= offered
    schemas = ToolRegistry(config.tools, ToolExecutionContext(call_id="c")).schemas()
    assert len(schemas) >= 2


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
        self.context = SimpleNamespace(transcript=[])
        self.tools = ToolRegistry([], ToolExecutionContext(call_id="c1"))
        self.captures, self.notes, self.spoken = [], [], []

    def set_pin_capture(self, enabled):
        self.captures.append(enabled)

    def add_system_note(self, text):
        self.notes.append(text)

    async def say(self, text, *, interruptible=True):
        assert self.state is SessionState.LISTENING and interruptible is False
        self.spoken.append(text)
        self.context.transcript.append(TranscriptEntry(Speaker.AGENT, text))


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


async def test_a_readback_waits_for_the_reply_and_a_yes_runs_the_tool():
    bodies = []

    def handler(request):
        body = json.loads(request.content)
        bodies.append(body)
        if request.url.path.endswith("/confirm"):
            return httpx.Response(200, json={"answer": "yes"})
        if "confirmation_token" in body:
            return httpx.Response(200, json={"status": "ok", "content": "Sent."})
        return httpx.Response(
            200, json={"status": "confirm", "content": "Not yet.", "readback": "Send it?", "confirmation_token": "t"}
        )

    session, _, _ = _install(handler)
    dispatch = session.tools._connector_dispatcher
    tool = SimpleNamespace(name="t.send", connector_target="t.send")
    assert await dispatch(tool, {"text": "x"}, None) == "Not yet."
    await asyncio.sleep(0.1)
    assert session.spoken == []
    session.state = SessionState.LISTENING
    await asyncio.sleep(0.1)
    assert session.spoken == ["Send it?"]
    session.context.transcript.append(TranscriptEntry(Speaker.USER, "haan"))
    assert await session.tools._builtins["confirm_action"]({}, None) == "Sent."
    assert bodies[1] == {"call_id": "c1", "confirmation_token": "t", "reply": "haan"}


async def test_nothing_is_spoken_after_the_call():
    session = FakeSession()
    speaker = connector_tools.Speaker(session)
    speaker.speak("late")
    session.state = SessionState.ENDED
    await asyncio.sleep(0.1)
    assert session.spoken == [] and not speaker._tasks
