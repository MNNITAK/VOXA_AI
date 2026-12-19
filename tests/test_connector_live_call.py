"""A confirmed connector action in a real :class:`VoiceSession`, with fake speech and model."""

from __future__ import annotations

import asyncio
import json
import time
from types import SimpleNamespace

import httpx
import pytest

from core.config.enums import Speaker
from core.config.schemas import ToolConfig
from core.engine.session import VoiceSession
from core.engine.tools.builtins import confirm, pin
from core.providers.base import ToolCall
from tests import fakes
from tests.fakes import quiet
from tests.test_connector_wiring import Room
from tests.test_engine import CREDENTIALS, _clean_state, build_config, start_transport  # noqa: F401 - autouse
from worker import connector_tools
from worker.bridge import ControlPlaneClient

pytestmark = pytest.mark.skipif(
    not hasattr(VoiceSession, "set_pin_capture"), reason="needs the engine follow-ups (W0-4)"
)

READBACK = "I will send this to your Telegram: Milk. Shall I go ahead? Please say yes or no."


async def _until(session, done, timeout=10.0):
    """Keep the line open, silent, until ``done()``."""
    deadline = time.monotonic() + timeout
    while not done() and time.monotonic() < deadline:
        await session.push_audio(quiet(20))
        await asyncio.sleep(0.02)
    assert done()


@pytest.mark.parametrize("reply,sent", [("Haan, bhej do.", True), ("Nahi.", False)])
async def test_the_caller_hears_the_readback_and_their_answer_decides(reply, sent):
    requests = []

    def control_plane(request):
        body = json.loads(request.content)
        requests.append((request.url.path.rsplit("/", 1)[1], body))
        if request.url.path.endswith("/confirm"):
            return httpx.Response(200, json={"answer": "yes" if "Haan" in body["reply"] else "no"})
        if "confirmation_token" in body:
            return httpx.Response(200, json={"status": "ok", "content": "The Telegram message was sent."})
        return httpx.Response(
            200,
            json={"status": "confirm", "content": "Not done.", "readback": READBACK, "confirmation_token": "tok-1"},
        )

    send = ToolConfig(
        kind="connector", name="telegram.send_message", connector_tool="telegram.send_message",
        description="Send.", json_schema={"type": "object", "properties": {"text": {"type": "string"}}},
    )
    config = build_config(first_message="Hi.", tools=[send, confirm.CONFIG, pin.CONFIG])
    session = VoiceSession("live", config, CREDENTIALS)
    plan = SimpleNamespace(call_id="live", guards=SimpleNamespace(pin_required=False))
    client = ControlPlaneClient("http://cp", "svc", transport=httpx.MockTransport(control_plane))
    connector_tools.install(session, Room(), client, plan, "call-token", lambda: "caller")

    advertised = [s["name"] if "name" in s else s["function"]["name"] for s in session.tools.schemas()]
    llm_name = next(n for n in advertised if n.startswith("telegram"))
    fakes.FakeLLM.replies = ["One moment."]
    session._media_ready = True
    pump = start_transport(session)
    try:
        await session.start()
        fakes.FakeLLM.next_tool_calls = [ToolCall(id="1", name=llm_name, arguments={"text": "Milk"})]
        fakes.FakeSTT.last_stream.inject("Send milk to my Telegram.")
        await _until(
            session,
            lambda: any(e.speaker == Speaker.AGENT and e.text == READBACK for e in session.context.transcript)
            and not session._floor_held,
        )
        assert [r[0] for r in requests] == ["execute"]

        fakes.FakeLLM.next_tool_calls = [ToolCall(id="2", name="confirm_action", arguments={})]
        fakes.FakeSTT.last_stream.inject(reply)
        await _until(session, lambda: len(requests) >= (3 if sent else 2))
        await _until(session, lambda: not fakes.FakeLLM.next_tool_calls)
    finally:
        pump.cancel()
        await session.aclose()

    assert requests[1] == ("confirm", {"call_id": "live", "confirmation_token": "tok-1", "reply": reply})
    assert len(requests) == (3 if sent else 2)
    assert "tok-1" not in str(session.snapshot()) and "tok-1" not in str(fakes.FakeLLM.last_messages)
