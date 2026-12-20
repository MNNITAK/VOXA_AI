"""Connector tools inside a call: one clear yes, begun after the whole question, runs one action once."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from core.config.schemas import ToolConfig
from core.engine.tools import ToolExecutionContext, ToolRegistry
from core.engine.tools.bridge import LOST_WINDOW_S, MAX_READBACKS, REPEAT_WINDOW_S, WAITING, ConnectorBridge
from core.engine.tools.builtins import confirm
from core.nlp.affirm import classify
from core.providers.base import ToolCall

READBACK = "I will message you: hello. Shall I do this?"


class Backend:
    """A control plane that confirms ``t.send`` and runs everything else."""

    def __init__(self):
        self.executed, self.answers, self.confirmed = [], [], set()
        self.tokens = 0
        self.gate: asyncio.Event | None = None
        self.fails: Exception | None = None
        self.result = {"status": "ok", "content": "Done."}

    async def execute_tool(self, tool, arguments, confirmation_token=None):
        if tool == "t.locked":
            return {"status": "pin_required", "content": "PIN first."}
        if tool == "t.send" and confirmation_token is None:
            self.tokens += 1
            return {
                "status": "confirm", "content": "Not done yet.",
                "readback": READBACK, "confirmation_token": f"secret-token-{self.tokens}",
            }
        if tool == "t.send":
            self.confirmed.remove(confirmation_token)
        self.executed.append((tool, arguments))
        if self.gate:
            await self.gate.wait()
        if self.fails:
            raise self.fails
        return dict(self.result)

    async def confirm_tool(self, confirmation_token, reply, waited_s=None):
        self.answers.append(reply)
        self.waited_s = waited_s
        answer = classify(reply).value
        if answer == "yes":
            self.confirmed.add(confirmation_token)
        return answer


class Conversation:
    """Drives the bridge as the worker does, with a clock that moves a second per step."""

    def __init__(self):
        self.now = 100.0
        self.spoken: list[str] = []
        self.words: list[str] = []
        self.pins, self.notes = 0, []
        self.backend = Backend()
        self.bridge = ConnectorBridge(
            self.backend, speak=self._speak, request_pin=self._pin,
            note=self.notes.append, clock=lambda: self.now,
        )

    def _speak(self, id, text):
        self.spoken.append(id)
        self.words.append(text)

    def _pin(self):
        self.pins += 1

    def start(self):
        self.now += 1
        self.bridge.readback_started(self.spoken[-1])

    def deliver(self):
        self.now += 1
        self.bridge.readback_delivered(self.spoken[-1])

    def ask(self):
        self.start()
        self.deliver()

    def caller(self, text, *, began=None):
        self.now += 1
        self.bridge.caller_spoke(text, self.now if began is None else began)

    def agent(self):
        self.now += 1
        self.bridge.agent_spoke()

    async def send(self, tool="t.send", **arguments):
        return await self.bridge.dispatch(
            SimpleNamespace(name="t_send", connector_target=tool), arguments or {"text": "hello"}, None
        )

    async def confirm(self):
        return await self.bridge.confirm_action({}, None)

    async def confirmed_send(self, **arguments):
        await self.send(**arguments)
        self.ask()
        self.caller("yes")
        return await self.confirm()

    @property
    def sends(self):
        return [a["text"] for _, a in self.backend.executed]


async def test_yes_to_the_readback_runs_it_once():
    talk = Conversation()
    result = await talk.send()
    assert "secret-token" not in result and READBACK not in result
    assert len(talk.spoken) == 1  # spoken by the engine, not left to the model
    talk.ask()
    talk.caller("Haan, bhej do")
    assert await talk.confirm() == "Done."
    assert talk.sends == ["hello"]
    assert "Done." in await talk.confirm()  # the same result, not a second message
    assert talk.sends == ["hello"]


# --------------------------------------------------------------------------- #
#  One yes, one action
# --------------------------------------------------------------------------- #


async def test_the_wait_is_counted_from_the_end_of_the_readback():
    talk = Conversation()
    await talk.send()
    talk.start()
    talk.now += 400  # a long email
    talk.deliver()
    talk.caller("yes")
    assert await talk.confirm() == "Done."
    assert talk.backend.waited_s == 1


async def test_an_old_yes_never_confirms_a_later_identical_request():
    """Blocker 1: the second read-back has the same words as the first."""
    talk = Conversation()
    await talk.confirmed_send()
    talk.caller("Send it again please")
    assert await talk.send() == "Not done yet."
    for _ in range(3):
        assert await talk.send() == WAITING
        assert await talk.confirm() == WAITING
    assert talk.sends == ["hello"]
    talk.ask()
    talk.caller("yes")
    assert await talk.confirm() == "Done."
    assert talk.sends == ["hello", "hello"]  # asked for twice, confirmed twice


async def test_a_finished_action_is_not_repeated_by_the_model():
    talk = Conversation()
    await talk.confirmed_send()
    for words in ("thank you", "what is the weather", "ok"):
        talk.caller(words)
        repeated = await talk.send()
        assert "already done" in repeated and "Done." in repeated
    assert talk.sends == ["hello"] and len(talk.spoken) == 1
    # Other arguments are another action.
    assert await talk.send(text="other") == "Not done yet."


@pytest.mark.parametrize("words", ["send it again", "ek baar aur bhejo", "dobara bhej do", "फिर से भेजो", "once more"])
async def test_the_caller_can_ask_for_it_again(words):
    talk = Conversation()
    await talk.confirmed_send()
    talk.caller(words)
    assert await talk.send() == "Not done yet."  # a new question, not a new message
    assert talk.sends == ["hello"]


async def test_long_afterwards_the_same_request_is_a_new_one():
    talk = Conversation()
    await talk.confirmed_send()
    talk.now += REPEAT_WINDOW_S + 1
    assert await talk.send() == "Not done yet."


async def test_an_automatic_action_is_not_repeated_but_a_lookup_is():
    talk = Conversation()
    talk.backend.result["acted"] = True
    await talk.send("t.auto", text="x")
    assert "already done" in await talk.send("t.auto", text="x")
    talk.backend.result["acted"] = False
    await talk.send("t.read", text="y")
    await talk.send("t.read", text="y")
    assert talk.sends == ["x", "y", "y"]


async def test_interrupting_a_running_action_neither_repeats_nor_hides_it():
    """The caller says "hello?" while it runs; the engine cancels the reply, not the message."""
    talk = Conversation()
    talk.backend.gate = asyncio.Event()
    await talk.send()
    talk.ask()
    talk.caller("yes")
    running = asyncio.create_task(talk.confirm())
    await asyncio.sleep(0)
    await asyncio.sleep(0.01)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    again = asyncio.create_task(talk.send())  # while the first still runs
    await asyncio.sleep(0.01)
    talk.backend.gate.set()
    assert await again == "Done."
    await asyncio.sleep(0.01)
    assert talk.sends == ["hello"]
    assert talk.notes == ["The action the caller confirmed (t.send) was done."]
    assert "already done" in await talk.send()


@pytest.mark.parametrize(
    "outcome",
    [
        {"status": "ok", "content": "Sent."},
        {"status": "unknown", "content": "It may have gone through."},
        {"status": "failed", "content": "It was refused."},
    ],
)
async def test_a_no_after_the_yes_hears_what_really_happens(outcome):
    """"Yes." - "No wait!" - the send has begun, so nobody may call it cancelled."""
    talk = Conversation()
    talk.backend.gate, talk.backend.result = asyncio.Event(), outcome
    await talk.send()
    talk.ask()
    talk.caller("yes")
    running = asyncio.create_task(talk.confirm())
    await asyncio.sleep(0.01)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    talk.caller("no wait")
    during = await talk.confirm()
    assert "already being carried out" in during and "cannot be stopped" in during
    talk.backend.gate.set()
    await asyncio.sleep(0.01)
    for _ in range(2):
        after = await talk.confirm()
        assert outcome["content"] in after and "Nothing is waiting" not in after
    assert talk.sends == ["hello"] and len(talk.notes) == 1
    talk.now += LOST_WINDOW_S + 1
    assert "Nothing is waiting" in await talk.confirm()


async def _fail_to_ask(talk):
    """The read-back never plays, until the bridge gives up."""
    for _ in range(MAX_READBACKS):
        talk.start()
        talk.bridge.readback_lost(talk.spoken[-1])


async def _interrupted_send(talk, **arguments):
    """Confirmed and running, and the caller has cut in."""
    talk.backend.gate = asyncio.Event()
    await talk.send(**arguments)
    talk.ask()
    talk.caller("yes")
    running = asyncio.create_task(talk.confirm())
    await asyncio.sleep(0.01)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running


async def test_an_action_that_could_not_be_asked_is_not_taken_for_the_one_before():
    talk = Conversation()
    await talk.confirmed_send()
    await talk.send(text="payment")
    await _fail_to_ask(talk)
    assert await talk.confirm() == "Nothing is waiting for confirmation."
    assert talk.sends == ["hello"] and "(t.send) was not done" in talk.notes[0]


async def test_an_action_that_failed_is_not_taken_for_the_one_before():
    talk = Conversation()
    await talk.confirmed_send()
    talk.backend.result = {"status": "failed", "content": "No."}
    assert await talk.send("t.pay", amount=5) == "No."
    assert await talk.confirm() == "Nothing is waiting for confirmation."


@pytest.mark.parametrize("over_the_readback", [True, False])
async def test_an_action_that_was_refused_is_not_taken_for_the_one_before(over_the_readback):
    talk = Conversation()
    await talk.confirmed_send()
    await talk.send(text="payment")
    talk.start()
    if not over_the_readback:
        talk.deliver()
    talk.caller("no")
    assert "said no" in await talk.confirm()
    assert await talk.confirm() == "Nothing is waiting for confirmation."
    assert talk.sends == ["hello"]


async def test_another_action_while_one_still_runs_keeps_them_apart():
    talk = Conversation()
    await _interrupted_send(talk)
    assert await talk.send(text="payment") == "Not done yet."
    assert await talk.confirm() == WAITING
    await _fail_to_ask(talk)
    during = await talk.confirm()
    assert "Nothing is waiting" in during and 't.send {"text": "hello"}' in during
    assert "already being carried out" in during and "payment" not in during
    talk.backend.gate.set()
    await asyncio.sleep(0.01)
    # The result arrives by itself, and as that of the first.
    assert "(t.send) was done" in talk.notes[-1] and "before the latest request" in talk.notes[-1]
    assert await talk.confirm() == "Nothing is waiting for confirmation."
    assert talk.sends == ["hello"]


async def test_a_second_confirmed_action_reports_itself():
    talk = Conversation()
    await _interrupted_send(talk)
    first = talk.backend.gate
    await _interrupted_send(talk, text="two")
    first.set()
    await asyncio.sleep(0.01)
    during = await talk.confirm()
    assert '{"text": "two"}' in during and "hello" not in during and "cannot be stopped" in during
    talk.backend.gate.set()
    await asyncio.sleep(0.01)
    after = await talk.confirm()
    assert '{"text": "two"}' in after and "Done." in after
    assert talk.sends == ["hello", "two"] and len(talk.notes) == 2


async def test_the_same_action_again_after_one_that_finished_or_still_runs():
    talk = Conversation()
    await _interrupted_send(talk)
    joined = asyncio.create_task(talk.send())  # the model repeats it: the same run
    await asyncio.sleep(0.01)
    assert "cannot be stopped" in await talk.confirm()
    talk.backend.gate.set()
    assert await joined == "Done."
    assert "already done" in await talk.send()
    assert "Done." in await talk.confirm()  # still about the only one there is
    talk.caller("send it again")
    assert await talk.send() == "Not done yet."
    await _fail_to_ask(talk)
    assert await talk.confirm() == "Nothing is waiting for confirmation."
    assert talk.sends == ["hello"]


async def test_a_lost_answer_is_reported_as_uncertain_and_not_retried():
    talk = Conversation()
    talk.backend.fails = TimeoutError("secret detail")
    result = await talk.confirmed_send()
    assert "may or may not have gone through" in result and "secret detail" not in result
    talk.backend.fails = None
    assert "may or may not" in await talk.send()
    assert talk.sends == ["hello"]
    # A lost lookup is only held back briefly.
    talk.backend.fails = TimeoutError()
    await talk.send("t.read", text="x")
    talk.backend.fails = None
    talk.now += LOST_WINDOW_S + 1
    assert await talk.send("t.read", text="x") == "Done."


async def test_a_refused_request_was_certainly_not_done():
    class Refused(Exception):
        status = 409

    class NeverSent(Exception):
        sent = False

    for error in (Refused(), NeverSent()):
        talk = Conversation()
        talk.backend.fails = error
        assert "did not go through" in await talk.confirmed_send()
        talk.backend.fails = None
        assert await talk.send() == "Not done yet."


# --------------------------------------------------------------------------- #
#  Heard in full, then answered
# --------------------------------------------------------------------------- #


async def test_a_yes_before_or_over_the_readback_does_not_count():
    talk = Conversation()
    await talk.send()
    talk.caller("yes")  # before it was spoken
    assert await talk.confirm() == WAITING
    talk.start()
    began = talk.now
    talk.caller("yes", began=began)  # over it
    assert "asked again" in await talk.confirm()
    assert len(talk.spoken) == 2 and talk.backend.answers == []
    talk.ask()
    talk.caller("yes")
    assert await talk.confirm() == "Done."


async def test_a_yes_begun_over_the_readback_but_transcribed_after_it_does_not_count():
    talk = Conversation()
    await talk.send()
    talk.start()
    began = talk.now
    talk.deliver()
    talk.caller("yes", began=began)
    assert "asked again" in await talk.confirm()
    assert talk.sends == []


async def test_a_turn_with_no_known_start_does_not_count():
    talk = Conversation()
    await talk.send()
    talk.ask()
    talk.now += 1
    talk.bridge.caller_spoke("yes", None)
    assert "asked again" in await talk.confirm()


async def test_a_second_yes_after_an_early_one_counts():
    talk = Conversation()
    await talk.send()
    talk.start()
    talk.caller("yes", began=talk.now)
    talk.deliver()
    talk.caller("yes")
    assert await talk.confirm() == "Done."


@pytest.mark.parametrize("words", ["no", "nahi nahi", "haan galat hai", "ruko"])
async def test_a_no_over_the_readback_cancels_at_once(words):
    talk = Conversation()
    await talk.send()
    talk.start()
    talk.caller(words, began=talk.now)
    await asyncio.sleep(0)
    assert talk.backend.answers == [words]  # closed in the control plane too
    talk.deliver()
    talk.caller("yes")
    assert "said no" in await talk.confirm()
    assert talk.sends == []


async def test_a_readback_that_did_not_play_is_spoken_again_and_never_confirmed():
    talk = Conversation()
    await talk.send()
    for n in range(MAX_READBACKS):
        assert len(talk.spoken) == n + 1
        talk.start()
        lost = talk.spoken[-1]
        talk.caller("yes")
        talk.bridge.readback_lost(lost)
        talk.bridge.readback_delivered(lost)  # too late: that one is void
    assert talk.notes == ["The caller could not be asked to confirm, so the action (t.send) was not done."]
    assert "Nothing is waiting" in await talk.confirm()
    assert talk.sends == []


async def test_an_answer_after_the_agent_said_something_else_does_not_count():
    """"Are you still there?" - "Yes." """
    talk = Conversation()
    await talk.send()
    talk.ask()
    talk.agent()
    talk.caller("yes")
    assert "asked again" in await talk.confirm()
    assert talk.sends == []


@pytest.mark.parametrize("first", ["ji", "um", "please"])
async def test_a_yes_to_another_question_is_not_added_to_the_reply(first):
    """"Shall I send it?" - "Ji." - "Do you also want the weather?" - "Haan." """
    talk = Conversation()
    await talk.send()
    talk.ask()
    talk.caller(first)
    talk.agent()
    talk.caller("haan")
    assert "asked again" in await talk.confirm()
    assert talk.backend.answers == [first] and talk.sends == []
    talk.ask()
    talk.caller("haan")
    assert await talk.confirm() == "Done."


async def test_a_yes_survives_a_filler_but_not_second_thoughts():
    for later, sent in (("", True), ("yes", True), ("no wait", False), ("make it 500", False)):
        talk = Conversation()
        await talk.send()
        talk.ask()
        talk.caller("yes")
        talk.agent()  # "One moment."
        if later:
            talk.caller(later)
        result = await talk.confirm()
        assert (result == "Done.") is sent and bool(talk.sends) is sent, later


async def test_more_words_without_a_known_start_undo_a_yes():
    talk = Conversation()
    await talk.send()
    talk.ask()
    talk.caller("yes")
    talk.now += 1
    talk.bridge.caller_spoke("but make it 500", None)
    assert "asked again" in await talk.confirm()
    assert talk.sends == []


async def test_waiting_is_not_an_attempt():
    """Item 5: however often the model calls confirm_action, the question is asked once."""
    talk = Conversation()
    await talk.send()
    for _ in range(5):
        assert await talk.confirm() == WAITING
    talk.ask()
    for _ in range(5):
        assert await talk.confirm() == WAITING
    assert len(talk.spoken) == 1
    talk.caller("yes")
    assert await talk.confirm() == "Done."


async def test_no_drops_it_and_unclear_asks_again_a_few_times():
    talk = Conversation()
    await talk.send()
    talk.ask()
    talk.caller("nahi")
    assert "said no" in await talk.confirm()

    await talk.send()
    for _ in range(MAX_READBACKS - 1):
        talk.ask()
        talk.caller("haan boliye")
        assert "asked again" in await talk.confirm()
    talk.ask()
    talk.caller("haan boliye")
    assert "not done" in await talk.confirm()
    assert talk.sends == [] and len(talk.spoken) == 1 + MAX_READBACKS


async def test_words_added_to_a_yes_are_judged_with_it():
    talk = Conversation()
    await talk.send()
    talk.ask()
    talk.caller("yes")
    talk.caller("no wait")
    assert "said no" in await talk.confirm()


async def test_a_new_question_replaces_the_old_one():
    talk = Conversation()
    await talk.send(text="one")
    first = talk.spoken[-1]
    assert "dropped" in await talk.send(text="two")
    assert not talk.bridge.wants(first)
    talk.bridge.readback_started(first)
    talk.bridge.readback_delivered(first)
    talk.caller("yes")
    assert await talk.confirm() == WAITING
    talk.ask()
    talk.caller("yes")
    await talk.confirm()
    assert talk.sends == ["two"]


async def test_an_answer_that_could_not_be_checked_can_be_checked_again():
    talk = Conversation()
    await talk.send()
    talk.ask()
    talk.caller("yes")
    real, calls = talk.backend.confirm_tool, []

    async def flaky(token, reply, waited_s):
        calls.append(reply)
        if len(calls) == 1:
            raise TimeoutError
        return await real(token, reply)

    talk.backend.confirm_tool = flaky
    assert "not done yet" in await talk.confirm()
    assert await talk.confirm() == "Done."


async def test_pin_required_starts_keypad_entry():
    talk = Conversation()
    assert await talk.send("t.locked") == "PIN first."
    assert talk.pins == 1


async def test_the_registry_runs_confirm_action_through_the_bridge():
    talk = Conversation()
    registry = ToolRegistry([confirm.CONFIG], ToolExecutionContext(call_id="c1"))
    refused = await registry.execute(ToolCall(id="1", name="confirm_action", arguments={}))
    assert not refused.ok  # never a silent success without a bridge
    registry.register(confirm.NAME, talk.bridge.confirm_action)
    result = await registry.execute(ToolCall(id="2", name="confirm_action", arguments={"caller_said": "yes"}))
    assert result.content == "Nothing is waiting for confirmation."


def test_confirm_action_outlasts_the_requests_it_makes():
    from control_plane.connectors.executor import RUN_TIMEOUT_S
    from worker.bridge import QUICK_TIMEOUT_S, TOOL_TIMEOUT_S

    assert confirm.CONFIG.timeout_ms / 1000 > QUICK_TIMEOUT_S + TOOL_TIMEOUT_S
    assert TOOL_TIMEOUT_S > RUN_TIMEOUT_S
    assert confirm.CONFIG.filler_phrase
    assert isinstance(confirm.CONFIG, ToolConfig)


def test_a_permission_that_was_read_out_is_an_answer_and_no_echo():
    """After the last word only the last words can still come back from the line."""
    from core.engine.turn import BargeInGate

    asked = (
        "While you are away: 1. You said: go ahead and send. So I will send an email to ravi@example.com. "
        "Subject: Lunch. Message: Lunch is at one. Shall I do this?"
    )
    for reply in ("Go ahead and send.", "Yes, go ahead and send"):
        assert BargeInGate.is_echo(reply, asked) and not BargeInGate.is_late_echo(reply, asked)
    for echo in ("Shall I do this?", "lunch is at one shall I do this", asked):
        assert BargeInGate.is_late_echo(echo, asked), echo


# --------------------------------------------------------------------------- #
#  Asked again
# --------------------------------------------------------------------------- #


async def test_who_heard_all_of_it_is_only_asked_the_question_again():
    talk = Conversation()
    await talk.send()
    talk.ask()
    talk.caller("and Voxa?")
    await talk.confirm()
    assert talk.words == [READBACK, "Shall I do this?"]
    # They know what it is about, so a yes over the short question counts.
    began = talk.now
    talk.start()
    talk.caller("haan ji", began=began)
    assert await talk.confirm() == "Done." and talk.sends == ["hello"]


async def test_a_yes_that_follows_something_else_still_needs_the_whole_question():
    talk = Conversation()
    await talk.send()
    talk.ask()
    talk.agent()
    talk.caller("yes")
    await talk.confirm()
    assert talk.words == [READBACK, READBACK] and talk.sends == []
    began = talk.now
    talk.start()
    talk.caller("yes", began=began)
    await talk.confirm()
    assert talk.sends == []


async def test_who_spoke_over_it_hears_all_of_it_again():
    talk = Conversation()
    await talk.send()
    began = talk.now
    talk.start()
    talk.caller("yes", began=began)
    talk.deliver()
    await talk.confirm()
    assert talk.words == [READBACK, READBACK] and talk.sends == []
