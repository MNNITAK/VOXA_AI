"""Connects a call's connector tools and keypad to the control plane (ARCHITECTURE §7.2, §7.3).

The policy lives in the control plane and the confirmation rules in
:mod:`core.engine.tools.bridge`; this only wires them to one session and room.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from typing import Any

from core.briefs.plan import CallPlan
from core.config.enums import Speaker as WhoSpoke
from core.config.schemas import AgentConfig, merge_variables
from core.engine.events import Event, EventType
from core.engine.session import SessionState, VoiceSession
from core.engine.tools.bridge import ConnectorBridge, PinCollector
from core.engine.tools.builtins import confirm, pin
from worker.bridge import TOOL_TIMEOUT_S, ControlPlaneClient

logger = logging.getLogger(__name__)

_POLL_S = 0.02
#: A caller in mid-sentence gets this long to finish before a line is spoken.
CALLER_FINISHES_S = 3.0
#: Above the engine's own allowance for audio still in the transport (0.35 s).
DELIVERY_GRACE_S = 1.0
#: Of the caller, sent along with a tool request (limits of ``ToolExecuteRequest``).
#: Many, because a list for the night is collected over a good part of a call.
HEARD_LINES, MAX_LINE = 30, 1_000
#: After the caller has left: for their last words to arrive, and for all of :func:`finish`.
#: livekit-agents ends the job 15 s after the room is gone, and the report is still to come.
LAST_WORDS_S, FINISH_S = 1.5, 7.0
STAR = "*"
_OVER = (SessionState.ENDING, SessionState.ENDED)


class CallTools:
    """:class:`~core.engine.tools.bridge.ToolBackend` for one call."""

    def __init__(
        self, client: ControlPlaneClient, call_id: str, call_token: str,
        heard: Callable[[], list[str]] = list,
    ) -> None:
        """``heard``: the caller's last lines, which the control plane takes times from."""
        self._client, self._call_id, self._call_token = client, call_id, call_token
        self._heard = heard

    async def execute_tool(
        self, tool: str, arguments: dict[str, Any], confirmation_token: str | None = None
    ) -> dict[str, Any]:
        body = {"call_id": self._call_id, "tool": tool, "arguments": arguments}
        if confirmation_token:
            body["confirmation_token"] = confirmation_token
        else:
            body["heard"] = self._heard()
        return await self._client.post_private(
            "/tools/execute", self._call_token, body, timeout_s=TOOL_TIMEOUT_S
        )

    async def confirm_tool(self, confirmation_token: str, reply: str, waited_s: float | None = None) -> str:
        body = {"call_id": self._call_id, "confirmation_token": confirmation_token, "reply": reply}
        if waited_s is not None:
            body["waited_s"] = waited_s
        return (await self._client.post_private("/tools/confirm", self._call_token, body))["answer"]

    async def submit_pin(self, digits: str) -> dict[str, Any]:
        return await self._client.post_private(
            f"/calls/{self._call_id}/pin", self._call_token, {"digits": digits}
        )

    async def ask_for_assistant(self) -> dict[str, Any]:
        return await self._client.post_private(f"/calls/{self._call_id}/assistant", self._call_token, {})


class Speaker:
    """Speaks fixed lines one after another, each once the current reply is over.

    ``VoiceSession.say()`` cancels the reply in progress, and a tool runs inside
    one, so a tool can only leave a line here.
    """

    def __init__(self, session: VoiceSession) -> None:
        self._session = session
        self._turn = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()
        self._heard = asyncio.Event()
        #: The read-back being spoken now.
        self.readback_id: str | None = None
        #: Set by :func:`install`, which needs a speaker to build one.
        self.bridge: ConnectorBridge | None = None
        self.caller = CallerSpeech()

    def readback(self, readback_id: str, text: str) -> None:
        """Speak a question that needs an answer, and tell the bridge how it went."""
        task = asyncio.create_task(self._readback(readback_id, text))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    def on_delivered(self) -> None:
        self._heard.set()

    async def say(self, text: str) -> None:
        async with self._turn:
            if await self._quiet():
                await self._session.say(text, interruptible=False)

    async def _readback(self, readback_id: str, text: str) -> None:
        bridge = self.bridge
        async with self._turn:
            if not await self._quiet() or not bridge.wants(readback_id):
                return
            self._heard.clear()
            self.readback_id = readback_id
            self.caller.clear()
            bridge.readback_started(readback_id)
            try:
                await self._session.say(
                    text, interruptible=False, delivered_event=EventType.READBACK_DELIVERED
                )
                await self._played()
            except asyncio.CancelledError:
                if asyncio.current_task().cancelling():
                    raise  # us, not the line
            # Set from the event itself, so before the caller can answer.
            if not self._heard.is_set() and self._session.state not in _OVER:
                logger.warning("a read-back did not play in full")
                bridge.readback_lost(readback_id)

    async def _quiet(self) -> bool:
        """Wait for a moment to speak; False when the call is over."""
        session = self._session
        patience = time.monotonic() + CALLER_FINISHES_S
        while True:
            if session.state in _OVER:
                return False
            if session.state is not SessionState.LISTENING or session.playback.is_draining:
                patience = time.monotonic() + CALLER_FINISHES_S
            elif not session.turn_detector.has_pending_text or time.monotonic() > patience:
                return True
            await asyncio.sleep(_POLL_S)

    async def _played(self) -> None:
        """Until the line is reported as heard, or has had every chance to be."""
        last_audio = time.monotonic()
        while not self._heard.is_set() and self._session.state not in _OVER:
            if self._session.playback.is_draining:
                last_audio = time.monotonic()
            elif time.monotonic() - last_audio > DELIVERY_GRACE_S:
                return
            await asyncio.sleep(_POLL_S)


class CallerSpeech:
    """When the caller turn in progress began, from the voice detector.

    A transcript arrives up to a second after the words, so its own time would
    make a "yes" spoken over the read-back look like an answer to it. Nor can it
    be told which of several sounds it belongs to, so the earliest counts: a
    cough before the "yes" costs one more question, the reverse would cost a
    wrong yes.
    """

    def __init__(self) -> None:
        self._began: float | None = None

    def on_speech(self) -> None:
        if self._began is None:
            self._began = time.monotonic()

    def clear(self) -> None:
        """Forget sounds that never became a turn."""
        self._began = None

    def take(self) -> float | None:
        began, self._began = self._began, None
        return began


def config_of(plan: CallPlan) -> AgentConfig:
    """The agent as this plan wants it."""
    config = AgentConfig.model_validate(plan.agent_config)
    if plan.variables:
        config.variables = merge_variables(config.variables, plan.variables)
    config.max_call_duration_s = min(config.max_call_duration_s, plan.max_duration_s)
    if plan.first_message is not None:
        config.first_message = plan.first_message
    return config


def install(
    session: VoiceSession,
    room: Any,
    client: ControlPlaneClient,
    plan: CallPlan,
    call_token: str,
    caller: Callable[[], str | None],
) -> PinCollector | None:
    """Wire one call. ``caller`` returns the caller's participant identity once known."""
    if not hasattr(session, "set_pin_capture"):
        # TEMPORARY(W0-4): this engine has no connector tools and no capture mode.
        return None

    backend = CallTools(client, plan.call_id, call_token, lambda: last_lines(session))
    speaker = Speaker(session)

    async def submit_pin(digits: str) -> dict[str, Any]:
        result = await backend.submit_pin(digits)
        if result.get("ok") and (unlocked := result.get("plan")):
            opened = CallPlan.from_wire(unlocked)
            session.take_over(config_of(opened), extra_context=opened.extra_context)
            session.metadata["timezone"] = opened.timezone  # for the time tool
        return result

    collector = PinCollector(
        submit_pin,
        set_pin_capture=session.set_pin_capture,
        say=speaker.say,
        add_system_note=session.add_system_note,
    )
    bridge = speaker.bridge = ConnectorBridge(
        backend, speak=speaker.readback, request_pin=collector.begin, note=session.add_system_note
    )
    session.question_gate = bridge
    _listen(session, bridge, speaker)

    async def request_pin(arguments: dict[str, Any], context: Any) -> str:  # noqa: ARG001
        return bridge.request_pin()

    session.tools.set_connector_dispatcher(bridge.dispatch)
    session.tools.register(confirm.NAME, bridge.confirm_action)
    session.tools.register(pin.NAME, request_pin)

    #: The owner plays a customer of their agent; the star key brings their assistant.
    star = plan.metadata.get("route") == "demo"
    switches: set[asyncio.Task[None]] = set()

    async def to_assistant() -> None:
        nonlocal star
        try:
            waiting = CallPlan.from_wire((await backend.ask_for_assistant())["plan"])
        except Exception as exc:  # noqa: BLE001 - the agent before it just goes on
            logger.warning("call %s: no switch to the assistant: %s", plan.call_id, type(exc).__name__)
            return
        star = False
        config = config_of(waiting)
        session.take_over(config, extra_context="")
        collector.begin(prompt=False)
        # Over whatever is being said.
        await session.say(config.first_message, interruptible=False)

    def on_dtmf(event: Any) -> None:
        # Only the caller's own keypad; a transferred-to party has none here.
        sender = getattr(event.participant, "identity", None)
        if sender is None or sender != caller():
            return
        if star and event.digit == STAR:
            if not switches:
                task = asyncio.create_task(to_assistant())
                switches.add(task)
                task.add_done_callback(switches.discard)
            return
        collector.on_digit(event.digit)

    room.on("sip_dtmf_received", on_dtmf)

    if plan.guards.pin_required:
        # The neutral pre-PIN greeting (§7.3 step 5) already asks for it.
        collector.begin(prompt=False)
    return collector


def last_lines(session: VoiceSession) -> list[str]:
    """What the caller said last, oldest first."""
    said = [e.text for e in session.context.transcript if e.speaker == WhoSpoke.USER]
    return [text[-MAX_LINE:] for text in said[-HEARD_LINES:]]


async def finish(session: VoiceSession) -> None:
    """The call is over. A yes to the open question counts although the caller left right after it."""
    gate = getattr(session, "question_gate", None)
    if gate is None:
        return
    try:
        async with asyncio.timeout(FINISH_S):
            heard_all = await session.take_last_words(LAST_WORDS_S) if gate.waiting else True
            await gate.finish(heard_all=heard_all)
    except Exception as exc:  # noqa: BLE001 - the call record must not be lost over this
        logger.warning("call %s: its last answer was not carried out: %s", session.call_id, type(exc).__name__)


def _listen(session: VoiceSession, bridge: ConnectorBridge, speaker: Speaker) -> None:
    """Report to the bridge who said what after what. Synchronous, so in order."""
    speech = speaker.caller

    def on_delivered(event: Event) -> None:  # noqa: ARG001
        if speaker.readback_id:
            bridge.readback_delivered(speaker.readback_id)
        speaker.on_delivered()

    subscribe = session.events.subscribe
    subscribe(EventType.USER_SPEECH_STARTED, lambda _: speech.on_speech())
    subscribe(EventType.TURN_COMPLETED, lambda e: bridge.caller_spoke(e.data["text"], speech.take()))
    subscribe(EventType.AGENT_SPEECH_STARTED, lambda _: bridge.agent_spoke())
    subscribe(EventType.READBACK_DELIVERED, on_delivered)
