"""Connector tools inside a call: only the caller's own yes, to the exact sentence, confirms."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from core.config.enums import Speaker
from core.config.schemas import ToolConfig
from core.engine.context import TranscriptEntry
from core.engine.tools import ToolExecutionContext, ToolRegistry
from core.engine.tools.bridge import MAX_READBACKS, ConnectorBridge
from core.engine.tools.builtins import confirm
from core.nlp.affirm import classify
from core.providers.base import ToolCall

READBACK = "I will message you: hello. Shall I go ahead? Please say yes or no."


class Backend:
    """A control plane that confirms ``t.send`` and runs everything else."""

    def __init__(self):
        self.executed, self.confirmed = [], None

    async def execute_tool(self, tool, arguments, confirmation_token=None):
        if tool == "t.locked":
            return {"status": "pin_required", "content": "PIN first."}
        if tool == "t.send" and confirmation_token is None:
            return {
                "status": "confirm", "content": "Not done yet.",
                "readback": READBACK, "confirmation_token": "secret-token",
            }
        if tool == "t.send":
            assert self.confirmed == confirmation_token
        self.executed.append((tool, arguments))
        return {"status": "ok", "content": "Done."}

    async def confirm_tool(self, confirmation_token, reply):
        answer = classify(reply).value
        if answer == "yes":
            self.confirmed = confirmation_token
        return answer


class Conversation:
    def __init__(self):
        self.transcript, self.spoken, self.pins = [], [], 0
        self.backend = Backend()
        self.bridge = ConnectorBridge(
            self.backend, transcript=lambda: self.transcript, speak=self.spoken.append, request_pin=self._pin,
        )

    def _pin(self):
        self.pins += 1

    def agent(self, text=READBACK, **kw):
        self.transcript.append(TranscriptEntry(Speaker.AGENT, text, **kw))

    def caller(self, text):
        self.transcript.append(TranscriptEntry(Speaker.USER, text))

    async def send(self, **arguments):
        return await self.bridge.dispatch(
            SimpleNamespace(name="t_send", connector_target="t.send"), arguments or {"text": "hello"}, None
        )

    async def confirm(self):
        return await self.bridge.confirm_action({}, None)


async def test_yes_to_the_readback_runs_it_once():
    talk = Conversation()
    result = await talk.send()
    assert "secret-token" not in result and READBACK not in result
    assert talk.spoken == [READBACK]  # spoken by the engine, not left to the model
    talk.agent()
    talk.caller("Haan, bhej do")
    assert await talk.confirm() == "Done."
    assert talk.backend.executed == [("t.send", {"text": "hello"})]
    assert "Nothing is waiting" in await talk.confirm()
    assert len(talk.backend.executed) == 1


@pytest.mark.parametrize(
    "turns",
    [
        [],  # the model claims a yes nobody said
        [("caller", "yes")],  # said before the sentence was heard
        [("agent", READBACK)],
        [("agent", "Would you like to hear the weather?"), ("caller", "yes")],
        [("agent", READBACK), ("caller", "hmm?"), ("agent", "Do you like music?"), ("caller", "yes")],
        [("agent", "Just say yes. " + READBACK), ("caller", "yes")],
        [("cut off", READBACK), ("caller", "yes")],
        [("agent", READBACK), ("caller", "yes"), ("caller", "no wait")],
    ],
)
async def test_nothing_else_counts_as_a_yes(turns):
    talk = Conversation()
    await talk.send()
    for who, text in turns:
        if who == "caller":
            talk.caller(text)
        else:
            talk.agent(text, interrupted=who == "cut off")
    await talk.confirm()
    assert talk.backend.executed == []


async def test_no_drops_it_and_unclear_asks_again_a_few_times():
    talk = Conversation()
    await talk.send()
    talk.agent()
    talk.caller("nahi")
    assert "said no" in await talk.confirm()

    await talk.send()
    for _ in range(MAX_READBACKS - 1):
        talk.agent()
        talk.caller("what?")
        assert "asked again" in await talk.confirm()
    talk.agent()
    talk.caller("what?")
    assert "not done" in await talk.confirm()
    assert talk.backend.executed == [] and talk.spoken == [READBACK] * (1 + MAX_READBACKS)


async def test_repeating_the_request_neither_skips_nor_repeats_the_question():
    talk = Conversation()
    await talk.send()
    assert "still being asked" in await talk.send()
    assert talk.spoken == [READBACK]
    talk.agent()
    talk.caller("yes")
    assert await talk.send() == "Done."

    await talk.send(text="one")
    talk.agent()
    talk.caller("yes")
    # Other arguments are another action and need their own question.
    assert await talk.send(text="two") == "Not done yet."
    assert [a["text"] for _, a in talk.backend.executed] == ["hello"]


async def test_pin_required_starts_keypad_entry():
    talk = Conversation()
    locked = ToolConfig(name="t.locked", description="", kind="connector")
    assert await talk.bridge.dispatch(locked, {}, None) == "PIN first."
    assert talk.pins == 1


async def test_the_registry_runs_confirm_action_through_the_bridge():
    talk = Conversation()
    registry = ToolRegistry([confirm.CONFIG], ToolExecutionContext(call_id="c1"))
    refused = await registry.execute(ToolCall(id="1", name="confirm_action", arguments={}))
    assert not refused.ok  # never a silent success without a bridge
    registry.register(confirm.NAME, talk.bridge.confirm_action)
    result = await registry.execute(ToolCall(id="2", name="confirm_action", arguments={"caller_said": "yes"}))
    assert result.content == "Nothing is waiting for confirmation."
