"""Connector tools inside a live call (ARCHITECTURE §7.2, §7.3). Owned by F4a.

Connector tools reach the call as ``ToolConfig(kind="connector")``, compiled per
workspace into the plan. :class:`ConnectorBridge` is the
:data:`~core.engine.tools.context.ConnectorDispatcher` the worker installs with
``ToolRegistry.set_connector_dispatcher()``. It only relays: the control plane's
executor enforces policy and holds the accounts, so no connector credential
ever reaches this process.

What *is* enforced here is what only the engine can know: that the caller heard
the whole read-back and then answered **it**. The model neither speaks the
read-back nor reports the answer. The engine speaks the sentence the control
plane wrote and reports, by id, when it has played; only speech that *begins*
after that can be a yes. Text injected into the model's context therefore
cannot obtain one, and neither can a yes to an earlier question.

:class:`PinCollector` gathers keypad digits while the engine drops speech.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from core.nlp.affirm import Answer, asks_again, classify

if TYPE_CHECKING:
    from core.config.schemas import ToolConfig
    from core.engine.tools.context import ToolExecutionContext

logger = logging.getLogger("core.engine.tools")

#: Times a read-back is spoken before the action is dropped.
MAX_READBACKS = 3
#: An action just done is not done again in this time, unless the caller asks for it.
REPEAT_WINDOW_S = 300.0
#: The same after a request without an answer, which may have been a mere lookup.
LOST_WINDOW_S = 60.0

UNAVAILABLE = "I could not do that right now. Tell the caller it did not go through."
NO_ANSWER = (
    "No answer came back, so it may or may not have gone through. Tell the caller exactly that. "
    "Do not try it again unless they ask you to."
)
WAITING = "The caller is still being asked to confirm this. Say nothing more about it and wait for their answer."
#: Of an action's description in a message to the model.
MAX_LABEL = 300


class ToolBackend(Protocol):
    """The control plane, for one call. Implemented by the worker's HTTP client."""

    async def execute_tool(
        self, tool: str, arguments: dict[str, Any], confirmation_token: str | None = None
    ) -> dict[str, Any]: ...

    async def confirm_tool(
        self, confirmation_token: str, reply: str, waited_s: float | None = None
    ) -> str:
        """``waited_s``: since the read-back ended."""
        ...

    async def submit_pin(self, digits: str) -> dict[str, Any]: ...


class QuestionGate(Protocol):
    """A question that the platform asks itself, as the engine sees it."""

    #: Name of the tool that acts on the answer. Takes no arguments.
    SETTLE: str

    @property
    def waiting(self) -> bool: ...

    @property
    def about_to_ask(self) -> bool: ...

    @property
    def answered(self) -> bool: ...

    async def finish(self, *, heard_all: bool = True) -> None: ...

#: The last sentence of a read-back, "Shall I do this?".
_CLOSING_QUESTION = re.compile(r"[^.!?।]+\?\s*$")


@dataclass
class _Pending:
    """One action waiting for a yes, and the read-back that asks for it."""

    tool: str
    arguments: dict[str, Any]
    readback: str
    #: Never shown to the model.
    token: str
    #: What the model sent. ``arguments`` are what the control plane made of it.
    requested: dict[str, Any]
    #: Of this one time it is spoken. Asking again takes a new id.
    id: str = field(default_factory=lambda: uuid.uuid4().hex)
    asked: int = 1
    started: bool = False
    #: When the caller had heard all of it.
    delivered_at: float | None = None
    #: The caller spoke over it.
    overlapped: bool = False
    #: The agent said something else after it, so a yes may answer that. Closed
    #: for good: what the caller says next can only take an earlier yes back.
    stale: bool = False
    #: A yes that cannot count, so the question is asked again.
    doubtful: bool = False
    #: They heard all of it an earlier time, with nothing else said since.
    known: bool = False
    #: What the caller said afterwards.
    replies: list[str] = field(default_factory=list)

    def again(self) -> _Pending:
        heard = self.delivered_at is not None and not self.overlapped
        return _Pending(
            self.tool, self.arguments, self.readback, self.token, self.requested, asked=self.asked + 1,
            known=(self.known or heard) and not self.stale,
        )

    @property
    def spoken(self) -> str:
        """Only the closing question to someone who has heard the rest."""
        closing = _CLOSING_QUESTION.search(self.readback) if self.known else None
        return closing.group().strip() if closing else self.readback


@dataclass(frozen=True)
class _Done:
    content: str
    at: float
    window_s: float


@dataclass
class _Run:
    """An action the caller confirmed, from its start."""

    tool: str
    label: str
    task: asyncio.Task[dict[str, Any]]
    ended_at: float | None = None
    #: Another action was asked for since.
    superseded: bool = False


def _key(tool: str, arguments: dict[str, Any]) -> str:
    return f"{tool} {json.dumps(arguments, sort_keys=True, default=str)}"


def _label(tool: str, arguments: dict[str, Any]) -> str:
    """Names one action to the model, which may have asked for several with one tool."""
    text = f"{tool} {json.dumps(arguments, ensure_ascii=False, default=str)}"
    return text if len(text) <= MAX_LABEL else text[:MAX_LABEL] + "…"


def _refusal(pending: _Pending) -> str:
    return (
        f"The caller said no, so this was not done: {_label(pending.tool, pending.arguments)}. "
        "If they have already said what they want instead, do that now. Otherwise ask."
    )


class ConnectorBridge:
    """Also the engine's :attr:`~core.engine.session.VoiceSession.question_gate`."""

    #: The tool that acts on the caller's answer.
    SETTLE = "confirm_action"

    def __init__(
        self,
        backend: ToolBackend,
        *,
        speak: Callable[[str, str], None],
        request_pin: Callable[[], None] | None = None,
        note: Callable[[str], None] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``speak(id, text)`` schedules a read-back to be spoken word for word,
        without interruption, once the current reply is over. Whoever speaks it
        reports through :meth:`readback_started`, then :meth:`readback_delivered`
        or :meth:`readback_lost`, with the same id. ``request_pin`` starts keypad
        capture; ``note`` tells the model something between turns."""
        self._backend = backend
        self._speak = speak
        self._request_pin = request_pin
        self._note = note or (lambda text: None)
        self._clock = clock
        self._pending: _Pending | None = None
        #: What to say of an action refused while its read-back was playing.
        self._refused: str | None = None
        self._running: dict[str, asyncio.Task[dict[str, Any]]] = {}
        self._done: dict[str, _Done] = {}
        #: The last action the caller confirmed.
        self._confirmed: _Run | None = None
        self._asked_again_at: float | None = None
        self._tasks: set[asyncio.Task[Any]] = set()
        #: Two at once would both act on one answer.
        self._judging = asyncio.Lock()

    # -- for the engine ------------------------------------------------------

    @property
    def waiting(self) -> bool:
        """A question is open, so nothing else may be said."""
        return self._pending is not None

    @property
    def about_to_ask(self) -> bool:
        return self._pending is not None and not self._pending.started

    @property
    def answered(self) -> bool:
        """The caller's words settle it, or call for the question once more. No model is needed."""
        pending = self._pending
        if pending is None:
            return self._refused is not None
        if pending.replies:
            return classify(" ".join(pending.replies)) is not Answer.UNCLEAR
        return pending.doubtful

    async def finish(self, *, heard_all: bool = True) -> None:
        """The call is over. Carry out what the caller agreed to with their last words, and nothing else.

        ``heard_all=False``: they had gone on speaking, so a yes may not be the end of it."""
        pending = self._pending
        if heard_all and pending and pending.replies and classify(" ".join(pending.replies)) is Answer.YES:
            await self.confirm_action({}, None)
        elif self._judging.locked():
            async with self._judging:
                pass
        if self._running:
            await asyncio.gather(*self._running.values(), return_exceptions=True)

    # -- what happens on the line --------------------------------------------

    def wants(self, readback_id: str) -> bool:
        """Whether this read-back still has to be spoken."""
        return self._pending is not None and self._pending.id == readback_id

    def readback_started(self, readback_id: str) -> None:
        if self.wants(readback_id):
            self._pending.started = True

    def readback_delivered(self, readback_id: str) -> None:
        if self.wants(readback_id):
            self._pending.delivered_at = self._clock()

    def readback_lost(self, readback_id: str) -> None:
        """Some of it never played. The caller cannot answer what they did not hear."""
        if self.wants(readback_id) and self._pending.delivered_at is None:
            tool = self._pending.tool
            if not self._ask_again():
                self._note(f"The caller could not be asked to confirm, so the action ({tool}) was not done.")

    def agent_spoke(self) -> None:
        """The agent began to say something. After it, a yes may be an answer to that instead."""
        pending = self._pending
        if pending and pending.delivered_at is not None:
            pending.stale = True

    def caller_spoke(self, text: str, began: float | None) -> None:
        """One finished caller turn. ``began``: when they started speaking, None if unknown."""
        now = self._clock()
        if asks_again(text):
            self._asked_again_at = now
        pending = self._pending
        if pending is None or not pending.started:
            return
        answer = classify(text)
        if pending.stale:
            pending.doubtful = answer is Answer.YES
            if answer is not Answer.YES:
                pending.replies.clear()  # "no wait", or a change: ask once more
            return
        if pending.delivered_at is not None and began is not None and began >= pending.delivered_at:
            pending.replies.append(text)
            return
        if pending.known and answer is Answer.YES:
            # They knew what it was about before the question was repeated.
            if pending.delivered_at is None:
                pending.delivered_at = now
            pending.replies.append(text)
            return
        # Spoken over the read-back, or nobody knows when. They cannot have
        # agreed to all of it, but they can have refused it.
        if answer is Answer.NO:
            self._pending = None
            self._refused = _refusal(pending)
            self._spawn(self._backend.confirm_tool(pending.token, text))
        else:
            pending.overlapped = True
            pending.doubtful = answer is Answer.YES
            if answer is not Answer.YES:
                pending.replies.clear()

    # -- what the model asks for ---------------------------------------------

    async def dispatch(
        self, config: ToolConfig, arguments: dict[str, Any], context: ToolExecutionContext  # noqa: ARG002
    ) -> str:
        """Run one ``kind="connector"`` tool."""
        tool = getattr(config, "connector_target", config.name)
        pending = self._pending
        if pending and pending.tool == tool and arguments in (pending.requested, pending.arguments):
            # The model repeated the request instead of calling confirm_action.
            return await self.confirm_action({}, context)
        key = _key(tool, arguments)
        if (earlier := self._earlier(key)) is not None:
            return (
                f"This was already done a moment ago and was not repeated: {_label(tool, arguments)}. The result was: "
                f"{earlier}\nIf the caller wants it done a second time, they have to ask for it again."
            )
        if key not in self._running:
            self._supersede()
        return await self._execute(tool, arguments)

    async def confirm_action(self, arguments: dict[str, Any], context: ToolExecutionContext) -> str:  # noqa: ARG002
        """Handler of the ``confirm_action`` builtin."""
        async with self._judging:
            judged = await self._judge()
        if isinstance(judged, str):
            return judged
        return await self._execute(judged.tool, judged.arguments, judged.token, requested=judged.requested)

    async def _judge(self) -> _Pending | str:
        """The action to carry out now, or what to tell the model."""
        pending = self._pending
        if pending is None:
            refused, self._refused = self._refused, None
            return refused or self._confirmed_outcome()
        if not pending.replies:
            if pending.overlapped or pending.stale:
                return self._repeat_question()
            return WAITING  # not heard or not answered yet, so not an attempt
        waited_s = max(0.0, self._clock() - pending.delivered_at)
        try:
            answer = await self._backend.confirm_tool(pending.token, " ".join(pending.replies), waited_s)
        except Exception as exc:  # noqa: BLE001 - judging an answer does nothing yet, so it can be repeated
            logger.warning("confirmation not checked: %s", type(exc).__name__)
            if getattr(exc, "status", None) == 409 and self.wants(pending.id):
                self._pending = None
                return "The confirmation has expired, so it was not done. Ask whether they still want it."
            return "The answer could not be checked, so it is not done yet. Call confirm_action again."
        if not self.wants(pending.id):
            return "Nothing is waiting for confirmation."
        if answer == "yes":
            # Dropped before running, so it cannot run twice.
            self._pending = None
            return pending
        if answer == "no":
            self._pending = None
            return _refusal(pending)
        return self._repeat_question()

    def request_pin(self) -> str:
        if self._request_pin is None:
            return "PIN entry is not possible on this call."
        self._request_pin()
        return "The caller is being asked to enter their PIN on the keypad. Say nothing more until they have."

    # -- internals -----------------------------------------------------------

    async def _execute(
        self, tool: str, arguments: dict[str, Any], token: str | None = None, *,
        requested: dict[str, Any] | None = None,
    ) -> str:
        key = _key(tool, arguments if requested is None else requested)
        task = self._running.get(key)
        run: _Run | None = None
        if task is None:
            task = self._spawn(self._request(key, tool, arguments, token))
            self._running[key] = task
            task.add_done_callback(lambda _: self._running.pop(key, None))
            if token:
                run = self._confirmed = _Run(tool, _label(tool, arguments), task)
                task.add_done_callback(lambda _: setattr(run, "ended_at", self._clock()))
        try:
            # The caller may interrupt while it runs. It still happens, so its
            # result must still be remembered.
            result = await asyncio.shield(task)
        except asyncio.CancelledError:
            if run:
                task.add_done_callback(lambda _: self._report_late(run))
            raise

        status = result.get("status")
        content = str(result.get("content") or UNAVAILABLE)
        if status == "confirm":
            if self._pending is not None:
                content += " The question before it was dropped: ask for that action again afterwards."
            self._refused = None
            settled = result.get("arguments") or arguments
            self._ask(_Pending(tool, settled, result["readback"], result["confirmation_token"], arguments))
        elif status == "pin_required":
            self.request_pin()
        return content

    async def _request(
        self, key: str, tool: str, arguments: dict[str, Any], token: str | None
    ) -> dict[str, Any]:
        window = REPEAT_WINDOW_S
        try:
            result = await self._backend.execute_tool(tool, arguments, token)
        except Exception as exc:  # noqa: BLE001 - a lost answer is an outcome, not an error
            logger.warning("connector tool %s: no answer: %s", tool, type(exc).__name__)
            status = getattr(exc, "status", None)
            if not getattr(exc, "sent", True) or (status is not None and status < 500):
                result = {"status": "failed", "content": UNAVAILABLE}
            else:
                result = {"status": "unknown", "content": NO_ANSWER}
                window = REPEAT_WINDOW_S if token else LOST_WINDOW_S
        # ``acted``: it changed something even though no confirmation was needed.
        if result.get("status") == "unknown" or (result.get("status") == "ok" and (token or result.get("acted"))):
            self._done[key] = _Done(str(result.get("content") or ""), self._clock(), window)
        return result

    def _supersede(self) -> None:
        """Another action begins, so "what became of it?" is no longer about the one before.

        One that still runs stays known until it ends: it cannot be stopped, and
        its result arrives as a note (:meth:`_report_late`).
        """
        if (run := self._confirmed) is None:
            return
        run.superseded = True
        if run.task.done():
            self._confirmed = None

    def _confirmed_outcome(self) -> str:
        """Nothing is waiting, perhaps because the caller said yes a moment ago and then "no wait"."""
        nothing = "Nothing is waiting for confirmation."
        run = self._confirmed
        if run is None:
            return nothing
        if not run.task.done():
            return (
                f"{nothing} The caller said yes to this earlier action and it is already being carried out, "
                f"so it cannot be stopped: {run.label}. Do not say that it was cancelled. "
                "You will be told its result."
            )
        stale = run.ended_at is not None and self._clock() - run.ended_at > LOST_WINDOW_S
        if run.superseded or stale or run.task.cancelled() or run.task.exception():
            return nothing
        return (
            f"The caller had already said yes to this action and it was carried out at once: {run.label}. "
            f"It was not cancelled. The result was: {run.task.result().get('content') or UNAVAILABLE}"
        )

    def _report_late(self, run: _Run) -> None:
        if run.task.cancelled() or run.task.exception():
            return
        outcome = {"ok": "was done", "unknown": "may or may not have gone through"}.get(
            str(run.task.result().get("status")), "was not done"
        )
        # A note has more weight with the model than a tool result, so it does
        # not repeat arguments, which can hold text written by others.
        which = " This is the one from before the latest request." if run.superseded else ""
        self._note(f"The action the caller confirmed ({run.tool}) {outcome}.{which}")

    def _earlier(self, key: str) -> str | None:
        """The result of the same action moments ago, unless the caller has asked for it again since."""
        done = self._done.get(key)
        if done is None or self._clock() - done.at > done.window_s:
            return None
        if self._asked_again_at is not None and self._asked_again_at > done.at:
            return None
        return done.content

    def _ask(self, pending: _Pending) -> None:
        self._pending = pending
        self._speak(pending.id, pending.spoken)

    def _ask_again(self) -> bool:
        """Speak the question once more; False when it has been asked often enough."""
        if self._pending.asked >= MAX_READBACKS:
            self._pending = None
            return False
        self._ask(self._pending.again())
        return True

    def _repeat_question(self) -> str:
        if not self._ask_again():
            return "The caller did not give a clear answer, so it was not done. Move on."
        return "There is no clear yes or no yet. The caller is being asked again. Say nothing more about it now."

    def _spawn(self, work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
        task = asyncio.create_task(work)
        self._tasks.add(task)
        task.add_done_callback(self._finished)
        return task

    def _finished(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()):
            logger.warning("connector request failed: %s", type(exc).__name__)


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
    ignored. While capturing, the engine neither prompts nor hangs up a silent
    caller, so this must end: after ``timeout_s`` without a key.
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
