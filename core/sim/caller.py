"""Simulated callers: a scripted one, and a driver for an LLM persona.

A script is a list of steps. In YAML each is a one-key mapping::

    - say: "Haan, boliye."             # waits for the agent to finish first
    - say: {text: "Hi", language: en-IN, after_s: 2}
    - interrupt: "Wait, stop."         # talks over the agent, once it is audible
    - dtmf: "123456#"
    - silence: 12
    - down: sim_llm                    # provider outage from here on
    - up: sim_llm
    - hangup
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol

from core.engine.events import EventType
from core.engine.session import SessionState, VoiceSession
from core.sim.vtime import wait_until

if TYPE_CHECKING:
    from core.sim.line import SimLine

#: Patience before a caller speaks although the agent has not.
AGENT_PATIENCE_S = 20.0


@dataclass(frozen=True)
class Say:
    """Wait for the agent to finish, pause, then speak."""

    text: str
    language: str | None = None
    #: Thinking time after the agent stops.
    after_s: float = 0.4
    #: False speaks immediately, whatever the agent is doing.
    wait: bool = True


@dataclass(frozen=True)
class Interrupt:
    """Speak over the agent once the caller has heard ``after_s`` of it."""

    text: str
    language: str | None = None
    after_s: float = 1.0


@dataclass(frozen=True)
class Press:
    """Send DTMF digits, after the agent finishes unless ``wait`` is False."""

    digits: str
    wait: bool = True


@dataclass(frozen=True)
class Silence:
    seconds: float


@dataclass(frozen=True)
class Outage:
    provider: str
    down: bool = True


@dataclass(frozen=True)
class HangUp:
    #: True cuts the agent off; False waits for it to finish.
    abrupt: bool = False


@dataclass(frozen=True)
class Do:
    """Run a hook mid-call, e.g. to cancel a brief or assert on the session."""

    action: Callable[[VoiceSession, SimLine], Awaitable[None] | None]


Step = Say | Interrupt | Press | Silence | Outage | HangUp | Do


class CallerMind(Protocol):
    """Decides the next line from the transcript so far; ``None`` hangs up."""

    async def next_line(self, transcript: list[tuple[str, str]]) -> str | None: ...


class Ear:
    """Tracks whether the agent has spoken since the caller last did."""

    def __init__(self, session: VoiceSession) -> None:
        self.session = session
        self._heard = 0
        self._answered = 0
        session.events.subscribe(EventType.AGENT_SPEECH_STARTED, self._on_speech)

    def _on_speech(self, _: Any) -> None:
        self._heard += 1

    def caller_spoke(self) -> None:
        self._answered = self._heard

    @property
    def over(self) -> bool:
        return self.session.state is SessionState.ENDED

    @property
    def agent_finished(self) -> bool:
        return (
            self._heard > self._answered
            and self.session.state is SessionState.LISTENING
            and not self.session.playback.is_draining
        )

    async def wait_for_turn(self, after_s: float) -> None:
        """Until the agent has been quiet for ``after_s``, or patience runs out."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + AGENT_PATIENCE_S
        while loop.time() < deadline and not self.over:
            await wait_until(
                lambda: self.agent_finished or self.over, timeout_s=deadline - loop.time()
            )
            quiet_until = loop.time() + after_s
            while self.agent_finished and loop.time() < quiet_until:
                await asyncio.sleep(0.02)
            if self.agent_finished:
                return

    async def wait_audible(self, seconds: float) -> None:
        await wait_until(
            lambda: self.over
            or (self.session.playback.is_draining and self.session.playback.played_ms >= seconds * 1000),
            timeout_s=AGENT_PATIENCE_S,
        )


class Caller(Protocol):
    async def run(self, session: VoiceSession, line: SimLine) -> None:
        """Play the caller's side. Returning without hanging up leaves the line open."""
        ...


class ScriptedCaller:
    def __init__(self, steps: Sequence[Step | str]) -> None:
        self.steps: list[Step] = [Say(s) if isinstance(s, str) else s for s in steps]

    async def run(self, session: VoiceSession, line: SimLine) -> None:
        ear = Ear(session)
        for step in self.steps:
            if ear.over or line.hung_up.is_set():
                return
            match step:
                case Say():
                    if step.wait:
                        await ear.wait_for_turn(step.after_s)
                    if not ear.over:
                        ear.caller_spoke()
                        await line.say(step.text, language=step.language)
                case Interrupt():
                    await ear.wait_audible(step.after_s)
                    if not ear.over:
                        ear.caller_spoke()
                        await line.say(step.text, language=step.language)
                case Press():
                    if step.wait:
                        await ear.wait_for_turn(0.4)
                    await line.press(step.digits)
                case Silence():
                    await asyncio.sleep(step.seconds)
                case Outage():
                    (line.down.add if step.down else line.down.discard)(step.provider)
                case HangUp():
                    if not step.abrupt:
                        await ear.wait_for_turn(0.2)
                    line.hang_up()
                case Do():
                    result = step.action(session, line)
                    if result is not None:
                        await result


class PersonaCaller:
    """Lets a :class:`CallerMind` hold the conversation for up to ``max_turns``."""

    def __init__(self, mind: CallerMind, *, max_turns: int = 8, language: str | None = None) -> None:
        self.mind = mind
        self.max_turns = max_turns
        self.language = language

    async def run(self, session: VoiceSession, line: SimLine) -> None:
        ear = Ear(session)
        for _ in range(self.max_turns):
            await ear.wait_for_turn(0.4)
            if ear.over:
                return
            said = await self.mind.next_line(
                [(str(e.speaker), e.text) for e in session.context.transcript]
            )
            if not said:
                break
            ear.caller_spoke()
            await line.say(said, language=self.language)
        await ear.wait_for_turn(0.2)
        line.hang_up()


_FIELDS: dict[str, Callable[[Any], Step]] = {
    "say": lambda v: Say(**v) if isinstance(v, dict) else Say(v),
    "interrupt": lambda v: Interrupt(**v) if isinstance(v, dict) else Interrupt(v),
    "dtmf": lambda v: Press(**v) if isinstance(v, dict) else Press(str(v)),
    "silence": lambda v: Silence(float(v)),
    "down": lambda v: Outage(v),
    "up": lambda v: Outage(v, down=False),
    "hangup": lambda v: HangUp(**(v if isinstance(v, dict) else {})),
}


def parse_steps(raw: Sequence[Any]) -> list[Step]:
    """YAML steps → step objects. Unknown keys raise."""
    steps: list[Step] = []
    for item in raw:
        key, value = (item, None) if isinstance(item, str) else next(iter(item.items()))
        if key not in _FIELDS or (isinstance(item, dict) and len(item) != 1):
            raise ValueError(f"unknown caller step: {item!r}; expected one of {sorted(_FIELDS)}")
        steps.append(_FIELDS[key](value))
    return steps
