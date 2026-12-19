"""Connects a call's connector tools and keypad to the control plane (ARCHITECTURE §7.2, §7.3).

The policy lives in the control plane and the confirmation rules in
:mod:`core.engine.tools.bridge`; this only wires them to one session and room.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from typing import Any

from core.briefs.plan import CallPlan
from core.engine.session import SessionState, VoiceSession
from core.engine.tools.bridge import ConnectorBridge, PinCollector
from core.engine.tools.builtins import confirm, pin
from worker.bridge import ControlPlaneClient

logger = logging.getLogger(__name__)

_POLL_S = 0.05
_OVER = (SessionState.ENDING, SessionState.ENDED)


class CallTools:
    """:class:`~core.engine.tools.bridge.ToolBackend` for one call."""

    def __init__(self, client: ControlPlaneClient, call_id: str, call_token: str) -> None:
        self._client, self._call_id, self._call_token = client, call_id, call_token

    async def execute_tool(
        self, tool: str, arguments: dict[str, Any], confirmation_token: str | None = None
    ) -> dict[str, Any]:
        body = {"call_id": self._call_id, "tool": tool, "arguments": arguments}
        if confirmation_token:
            body["confirmation_token"] = confirmation_token
        return await self._client.post_private("/tools/execute", self._call_token, body)

    async def confirm_tool(self, confirmation_token: str, reply: str) -> str:
        body = {"call_id": self._call_id, "confirmation_token": confirmation_token, "reply": reply}
        return (await self._client.post_private("/tools/confirm", self._call_token, body))["answer"]

    async def submit_pin(self, digits: str) -> dict[str, Any]:
        return await self._client.post_private(
            f"/calls/{self._call_id}/pin", self._call_token, {"digits": digits}
        )


class Speaker:
    """Speaks fixed lines one after another, each once the current reply is over.

    ``VoiceSession.say()`` cancels the reply in progress, and a tool runs inside
    one, so a tool can only leave a line here.
    """

    def __init__(self, session: VoiceSession) -> None:
        self._session = session
        self._turn = asyncio.Lock()
        self._tasks: set[asyncio.Task[None]] = set()

    def speak(self, text: str) -> None:
        task = asyncio.create_task(self.say(text))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def say(self, text: str) -> None:
        session = self._session
        async with self._turn:
            while session.state is not SessionState.LISTENING or session.playback.is_draining:
                if session.state in _OVER:
                    return
                await asyncio.sleep(_POLL_S)
            await session.say(text, interruptible=False)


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

    backend = CallTools(client, plan.call_id, call_token)
    speaker = Speaker(session)
    collector = PinCollector(
        backend.submit_pin,
        set_pin_capture=session.set_pin_capture,
        say=speaker.say,
        add_system_note=session.add_system_note,
    )
    bridge = ConnectorBridge(
        backend,
        transcript=lambda: session.context.transcript,
        speak=speaker.speak,
        request_pin=collector.begin,
    )

    async def request_pin(arguments: dict[str, Any], context: Any) -> str:  # noqa: ARG001
        return bridge.request_pin()

    session.tools.set_connector_dispatcher(bridge.dispatch)
    session.tools.register(confirm.NAME, bridge.confirm_action)
    session.tools.register(pin.NAME, request_pin)

    def on_dtmf(event: Any) -> None:
        # Only the caller's own keypad; a transferred-to party has none here.
        sender = getattr(event.participant, "identity", None)
        if sender is not None and sender == caller():
            collector.on_digit(event.digit)

    room.on("sip_dtmf_received", on_dtmf)

    if plan.guards.pin_required:
        # The neutral pre-PIN greeting (§7.3 step 5) already asks for it.
        collector.begin(prompt=False)
    return collector
