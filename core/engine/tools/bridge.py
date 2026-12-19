"""Connector tools inside a live call (ARCHITECTURE §7.2, §7.3). Owned by F4a.

Connector tools reach the call as ``ToolConfig(kind="connector")``, compiled per
workspace into the plan. :class:`ConnectorBridge` is the
:data:`~core.engine.tools.context.ConnectorDispatcher` the worker installs with
``ToolRegistry.set_connector_dispatcher()``. It only relays: the control plane's
executor enforces policy and holds the accounts, so no connector credential
ever reaches this process.

What *is* enforced here is what only the engine can know: that the caller heard
the exact read-back and answered **it**. The model neither speaks the read-back
nor reports the answer. The engine speaks the sentence the control plane wrote,
and the answer is read from the transcript. Text injected into the model's
context therefore cannot obtain a yes.

:class:`PinCollector` gathers keypad digits while the engine drops speech.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from core.config.enums import Speaker

if TYPE_CHECKING:
    from core.config.schemas import ToolConfig
    from core.engine.context import TranscriptEntry
    from core.engine.tools.context import ToolExecutionContext

logger = logging.getLogger("core.engine.tools")

#: Times a read-back is spoken before the action is dropped.
MAX_READBACKS = 3

UNAVAILABLE = "I could not do that right now. Tell the caller it did not go through."


class ToolBackend(Protocol):
    """The control plane, for one call. Implemented by the worker's HTTP client."""

    async def execute_tool(
        self, tool: str, arguments: dict[str, Any], confirmation_token: str | None = None
    ) -> dict[str, Any]: ...

    async def confirm_tool(self, confirmation_token: str, reply: str) -> str: ...

    async def submit_pin(self, digits: str) -> dict[str, Any]: ...


@dataclass
class _Pending:
    tool: str
    arguments: dict[str, Any]
    readback: str
    #: Never shown to the model.
    token: str
    spoken: int = 1


def _same_text(a: str, b: str) -> bool:
    return " ".join(a.split()) == " ".join(b.split())


class ConnectorBridge:
    def __init__(
        self,
        backend: ToolBackend,
        *,
        transcript: Callable[[], Sequence[TranscriptEntry]],
        speak: Callable[[str], None],
        request_pin: Callable[[], None] | None = None,
    ) -> None:
        """``speak`` schedules a line to be spoken word for word, without
        interruption, once the current reply is over. ``request_pin`` starts
        keypad capture."""
        self._backend = backend
        self._transcript = transcript
        self._speak = speak
        self._request_pin = request_pin
        self._pending: _Pending | None = None

    async def dispatch(
        self, config: ToolConfig, arguments: dict[str, Any], context: ToolExecutionContext  # noqa: ARG002
    ) -> str:
        """Run one ``kind="connector"`` tool."""
        tool = getattr(config, "connector_target", config.name)
        pending = self._pending
        if pending and (pending.tool, pending.arguments) == (tool, arguments):
            # The model repeated the request instead of calling confirm_action.
            if self._reply(pending.readback) is None:
                return "The caller is still being asked to confirm this. Wait for their answer."
            return await self.confirm_action({}, context)
        return await self._execute(tool, arguments)

    async def confirm_action(self, arguments: dict[str, Any], context: ToolExecutionContext) -> str:  # noqa: ARG002
        """Handler of the ``confirm_action`` builtin."""
        pending = self._pending
        if pending is None:
            return "Nothing is waiting for confirmation."
        reply = self._reply(pending.readback)
        if reply is None:
            return self._ask_again(pending)
        answer = await self._backend.confirm_tool(pending.token, reply)
        if answer == "yes":
            # Dropped before running, so it cannot run twice.
            self._pending = None
            return await self._execute(pending.tool, pending.arguments, pending.token)
        if answer == "no":
            self._pending = None
            return "The caller said no, so it was not done. Ask what they would like instead."
        return self._ask_again(pending)

    def request_pin(self) -> str:
        if self._request_pin is None:
            return "PIN entry is not possible on this call."
        self._request_pin()
        return "The caller is being asked to enter their PIN on the keypad. Say nothing more until they have."

    async def _execute(self, tool: str, arguments: dict[str, Any], token: str | None = None) -> str:
        result = await self._backend.execute_tool(tool, arguments, token)
        status = result.get("status")
        if status == "confirm":
            self._pending = _Pending(tool, arguments, result["readback"], result["confirmation_token"])
            self._speak(result["readback"])
        elif status == "pin_required":
            self.request_pin()
        return str(result.get("content") or UNAVAILABLE)

    def _ask_again(self, pending: _Pending) -> str:
        if pending.spoken >= MAX_READBACKS:
            self._pending = None
            return "The caller did not give a clear answer, so it was not done. Move on."
        pending.spoken += 1
        self._speak(pending.readback)
        return "There is no clear yes or no yet. The caller is being asked again. Say nothing more about it now."

    def _reply(self, readback: str) -> str | None:
        """What the caller said directly after hearing the whole read-back, or None.

        Directly: if the agent said anything else in between, a "yes" may be an
        answer to that.
        """
        said: list[str] = []
        for entry in reversed(self._transcript()):
            if entry.speaker == Speaker.USER:
                said.append(entry.text)
            elif entry.speaker == Speaker.AGENT:
                # Whatever the agent said after the caller's last words does not matter.
                if not said:
                    continue
                heard = not entry.interrupted and _same_text(entry.text, readback)
                return " ".join(reversed(said)) if heard else None
        return None


# --------------------------------------------------------------------------- #
#  Keypad PIN
# --------------------------------------------------------------------------- #

PIN_MAX_DIGITS = 8
#: Without a key press for this long, give up and return to the conversation.
PIN_TIMEOUT_S = 30.0

PIN_PROMPT = "Please enter your PIN on the phone keypad, then press hash. Please do not say it aloud."
PIN_TIMED_OUT = "I did not get a PIN. We can try again whenever you like."
PIN_FAILED = "I could not check the PIN right now. Please try again in a moment."


class PinCollector:
    """Collects a PIN from the keypad.

    From :meth:`begin` until it ends, speech is not transcribed
    (``set_pin_capture``). Digits live only in this object and only until they
    are sent; they are never logged, and keys pressed at any other time are
    ignored.
    """

    def __init__(
        self,
        submit: Callable[[str], Awaitable[dict[str, Any]]],
        *,
        set_pin_capture: Callable[[bool], None],
        say: Callable[[str], Awaitable[None]],
        add_system_note: Callable[[str], None],
        timeout_s: float = PIN_TIMEOUT_S,
    ) -> None:
        self._submit = submit
        self._set_capture = set_pin_capture
        self._say = say
        self._add_note = add_system_note
        self._timeout_s = timeout_s
        self._digits = ""
        self._active = False
        self._checking = False
        self._timer: asyncio.TimerHandle | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    @property
    def active(self) -> bool:
        return self._active

    def begin(self, *, prompt: bool = True) -> None:
        """Start capturing. ``prompt=False`` when the greeting already asked."""
        if self._active:
            return
        self._active = True
        self._digits = ""
        self._set_capture(True)
        self._restart_timer()
        if prompt:
            self._spawn(self._say(PIN_PROMPT))

    def on_digit(self, key: str) -> None:
        """One key: a digit, ``#`` to finish or ``*`` to start over."""
        if not self._active or self._checking:
            return
        self._restart_timer()
        if key == "*":
            self._digits = ""
        elif key == "#":
            if self._digits:
                self._send()
        elif len(key) == 1 and key.isascii() and key.isdigit():
            self._digits += key
            if len(self._digits) >= PIN_MAX_DIGITS:
                self._send()

    def _send(self) -> None:
        digits, self._digits = self._digits, ""
        self._checking = True
        self._stop_timer()
        self._spawn(self._check(digits))

    async def _check(self, digits: str) -> None:
        try:
            result = await self._submit(digits)
        except Exception as exc:  # noqa: BLE001 - the message could quote the request
            logger.warning("PIN check failed: %s", type(exc).__name__)
            result = {"ok": False, "retry": False, "message": PIN_FAILED}
        finally:
            self._checking = False
        if result.get("ok"):
            if note := result.get("context"):
                self._add_note(note)
            self._end()
        elif result.get("retry"):
            self._restart_timer()
        else:
            self._end()
        if message := result.get("message"):
            await self._say(message)

    def _end(self) -> None:
        self._active = False
        self._digits = ""
        self._stop_timer()
        self._set_capture(False)

    def _timed_out(self) -> None:
        if self._active and not self._checking:
            self._end()
            self._spawn(self._say(PIN_TIMED_OUT))

    def _restart_timer(self) -> None:
        self._stop_timer()
        self._timer = asyncio.get_running_loop().call_later(self._timeout_s, self._timed_out)

    def _stop_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _spawn(self, work: Awaitable[None]) -> None:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def aclose(self) -> None:
        self._active = False
        self._digits = ""
        self._stop_timer()
        for task in list(self._tasks):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
