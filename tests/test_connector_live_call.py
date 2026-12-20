"""A confirmed connector action in a real :class:`VoiceSession`, with fake speech and model."""

from __future__ import annotations

import asyncio
import json
import sys
import time
from types import SimpleNamespace

import httpx
import pytest

from core.config.schemas import ToolConfig
from core.engine.events import EventType
from core.engine.session import SessionState, VoiceSession
from core.engine.tools.builtins import confirm, pin
from core.nlp.affirm import classify
from core.providers.base import ToolCall, Transcript
from tests import fakes
from tests.fakes import quiet, speech
from tests.test_connector_wiring import Room
from tests.test_engine import CREDENTIALS, _clean_state, build_config, start_transport  # noqa: F401 - autouse
from worker import connector_tools
from worker.bridge import ControlPlaneClient

if not hasattr(VoiceSession, "note_keypress"):
    pytest.skip("needs the engine follow-ups (W0-4)", allow_module_level=True)

READBACK = "I will send this to your Telegram: Milk. Shall I do this?"
SEND = ToolConfig(
    kind="connector", name="telegram.send_message", connector_tool="telegram.send_message",
    description="Send.", json_schema={"type": "object", "properties": {"text": {"type": "string"}}},
)


async def _until(session, done, timeout=10.0):
    """Keep the line open, silent, until ``done()``."""
    deadline = time.monotonic() + timeout
    while not done() and time.monotonic() < deadline:
        await session.push_audio(quiet(20))
        await asyncio.sleep(0.02)
    assert done()


class Line:
    """A live call with a control plane that asks, judges with the real lexicon, and sends."""

    def __init__(self, *, pin_required=False, **config):
        self.requests, self.delivered = [], 0
        self.session = VoiceSession(
            "live", build_config(first_message="Hi.", tools=[SEND, confirm.CONFIG, pin.CONFIG], **config), CREDENTIALS
        )
        self.session.events.subscribe(EventType.READBACK_DELIVERED, self._count)
        plan = SimpleNamespace(call_id="live", metadata={}, guards=SimpleNamespace(pin_required=pin_required))
        client = ControlPlaneClient("http://cp", "svc", transport=httpx.MockTransport(self._answer))
        connector_tools.install(self.session, Room(), client, plan, "call-token", lambda: "caller")
        names = [s["name"] if "name" in s else s["function"]["name"] for s in self.session.tools.schemas()]
        self.send_name = next(n for n in names if n.startswith("telegram"))

    def _count(self, _):
        self.delivered += 1

    def _answer(self, request):
        path, body = request.url.path.rsplit("/", 1)[1], json.loads(request.content)
        self.requests.append((path, body))
        if path == "confirm":
            return httpx.Response(200, json={"answer": classify(body["reply"]).value})
        if "confirmation_token" in body:
            return httpx.Response(200, json={"status": "ok", "content": "The Telegram message was sent."})
        return httpx.Response(200, json={
            "status": "confirm", "content": "Not done.", "readback": READBACK, "confirmation_token": "tok-1",
        })

    async def __aenter__(self):
        fakes.FakeLLM.replies = ["One moment."]
        self.session._media_ready = True
        self._pump = start_transport(self.session)
        await self.session.start()
        return self

    async def __aexit__(self, *_):
        self._pump.cancel()
        await self.session.aclose()

    async def until(self, done):
        await _until(self.session, done)

    async def say(self, words, tool=None, arguments=None):
        """The caller speaks, and the model answers with a tool call."""
        if tool:
            fakes.FakeLLM.next_tool_calls = [ToolCall(id="x", name=tool, arguments=arguments or {})]
        # Real sound: the engine, too, goes by when the voice began.
        sound = speech(600) + quiet(300)
        for at in range(0, len(sound), 640):
            await self.session.push_audio(sound[at : at + 640])
            await asyncio.sleep(0.02)
        fakes.FakeSTT.last_stream.inject(words)

    @property
    def paths(self):
        return [path for path, _ in self.requests]

    @property
    def sends(self):
        return sum("confirmation_token" in body for path, body in self.requests if path == "execute")


@pytest.mark.parametrize("reply,sent", [("Haan, bhej do.", 1), ("Yes.", 1), ("Nahi.", 0)])
async def test_the_caller_hears_the_readback_and_their_answer_decides(reply, sent):
    async with Line() as line:
        await line.say("Send milk to my Telegram.", line.send_name, {"text": "Milk"})
        await line.until(lambda: line.delivered == 1)
        assert line.paths == ["execute"]
        await line.say(reply, "confirm_action")
        await line.until(lambda: len(line.requests) >= 2 + sent)
        await line.until(lambda: not fakes.FakeLLM.next_tool_calls)
        assert 0 <= line.requests[1][1].pop("waited_s") < 30
        assert line.requests[1] == ("confirm", {"call_id": "live", "confirmation_token": "tok-1", "reply": reply})
        assert line.sends == sent and len(line.requests) == 2 + sent
        assert "tok-1" not in str(line.session.snapshot()) and "tok-1" not in str(fakes.FakeLLM.last_messages)

        if sent:  # the model tries the same again on the next, unrelated turn
            await line.until(lambda: not line.session.playback.is_draining)
            await line.say("Thank you very much indeed.", line.send_name, {"text": "Milk"})
            await line.until(lambda: "already done" in str(fakes.FakeLLM.last_messages))
            assert line.sends == 1


async def test_an_answer_in_the_words_of_the_question_is_heard(monkeypatch):
    quoted = "You said: go ahead and send. So I will send an email to Ravi. Message: Lunch is at one. Shall I do this?"
    monkeypatch.setattr(sys.modules[__name__], "READBACK", quoted)
    async with Line() as line:
        await line.say("Send milk to my Telegram.", line.send_name, {"text": "Milk"})
        await line.until(lambda: line.delivered == 1)
        line.session._on_transcript(Transcript(text="lunch is at one shall I do this", is_final=True, provider="x"))
        assert not line.session.turn_detector.has_pending_text
        await line.say("Go ahead and send.", "confirm_action")
        await line.until(lambda: len(line.requests) >= 2)
        assert line.requests[1][1]["reply"] == "Go ahead and send."


@pytest.mark.parametrize("early", ["yes, send it", "yes"])
async def test_a_yes_over_the_readback_is_asked_for_again(early):
    async with Line() as line:
        await line.say("Send milk to my Telegram.", line.send_name, {"text": "Milk"})
        await line.until(lambda: line.session._floor_held and line.session.playback.played_ms > 100)
        await line.say(early, "confirm_action")
        if early == "yes":
            # The engine ignores a bare "yes" here, so the caller repeats it.
            await line.until(lambda: line.delivered == 1)
            await line.say("yes")
        await line.until(lambda: line.delivered == 2)  # spoken a second time
        assert line.paths == ["execute"]
        await line.say("yes", "confirm_action")
        await line.until(lambda: line.sends == 1)


@pytest.mark.parametrize("reply", ["haan", "yes"])
async def test_a_yes_the_voice_detector_missed_is_asked_for_again(reply):
    """Nobody knows when it was said, so it cannot confirm anything, nor be ignored."""
    async with Line() as line:
        await line.say("Send milk to my Telegram.", line.send_name, {"text": "Milk"})
        await line.until(lambda: line.delivered == 1)
        fakes.FakeLLM.next_tool_calls = [ToolCall(id="x", name="confirm_action", arguments={})]
        fakes.FakeSTT.last_stream.inject(reply)
        await line.until(lambda: line.delivered == 2)
        assert line.paths == ["execute"]
        await line.say(reply, "confirm_action")
        await line.until(lambda: line.sends == 1)


def _said(line, words):
    return [e.text for e in line.session.context.transcript if words in e.text]


async def test_the_platform_asks_once_and_no_model_asks_as_well():
    """The first live reminder: three questions, the last of them lost with the line."""
    async with Line() as line:
        fakes.FakeLLM.replies = ["At twelve fifty-three. Is that okay?"]
        asked = "Remind me after three minutes around twelve fifty three"
        await line.say(asked, line.send_name, {"text": "Milk"})
        await line.until(lambda: line.delivered == 1)
        assert line.requests[0][1]["heard"] == [asked]
        assert not _said(line, "Is that okay?")
        fakes.FakeLLM.replies = ["It is set."]
        await line.say("Yeah.")  # and the model does not call confirm_action
        await line.until(lambda: line.sends == 1)
        await line.until(lambda: _said(line, "It is set."))
        assert line.delivered == 1


async def test_nothing_the_model_says_replaces_an_answer():
    async with Line() as line:
        await line.say("Send milk to my Telegram.", line.send_name, {"text": "Milk"})
        await line.until(lambda: line.delivered == 1)
        fakes.FakeLLM.replies = ["Great, all done!"]
        await line.say("What was that about the weather?")
        await line.until(lambda: line.delivered == 2)
        assert line.sends == 0 and not _said(line, "all done")


@pytest.mark.parametrize("last,sent", [("Yeah.", 1), ("Yeah, but", 0), ("No.", 0), (None, 0)])
async def test_the_last_words_before_hanging_up_count(last, sent):
    async with Line() as line:
        await line.say("Send milk to my Telegram.", line.send_name, {"text": "Milk"})
        await line.until(lambda: line.delivered == 1)
        if last:
            sound = speech(600)
            for at in range(0, len(sound), 640):
                await line.session.push_audio(sound[at : at + 640])
                await asyncio.sleep(0.02)
            asyncio.get_running_loop().call_later(0.3, fakes.FakeSTT.last_stream.inject, last)
        await connector_tools.finish(line.session)
        assert line.sends == sent
        if last:
            assert _said(line, last)


@pytest.mark.parametrize("pause,written_first", [(1200, False), (100, True)])
async def test_a_yes_does_not_count_when_the_line_closed_on_more_speech(pause, written_first):
    """"Yeah, but-": the rest was never written down."""
    async with Line() as line:
        await line.say("Send milk to my Telegram.", line.send_name, {"text": "Milk"})
        await line.until(lambda: line.delivered == 1)

        async def push(sound):
            for at in range(0, len(sound), 640):
                await line.session.push_audio(sound[at : at + 640])
                await asyncio.sleep(0.02)

        await push(speech(400) + quiet(pause))
        if written_first:
            fakes.FakeSTT.last_stream.inject("Yeah.")
        await push(speech(600))
        if not written_first:
            fakes.FakeSTT.last_stream.inject("Yeah.")
        await connector_tools.finish(line.session)
        assert line.sends == 0


async def test_typing_a_pin_is_not_silence():
    """Item 7: the caller says nothing while looking for the keypad."""
    async with Line(
        pin_required=True, turn_detection={"silence_timeout_ms": 2000, "max_silence_prompts": 0},
    ) as line:
        ends = time.monotonic() + 4
        while time.monotonic() < ends:
            await line.session.push_audio(quiet(20))
            await asyncio.sleep(0.02)
        assert line.session.pin_capture and line.session.state not in (SessionState.ENDING, SessionState.ENDED)
