"""One simulated call of a quality check: the real engine, with the model on both ends.

No phone is dialled and nothing leaves the process but the metered model requests.
The agent's speech providers are simulated and its tools only pretend to work.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

from control_plane.builder import checks
from control_plane.builder.budget import RunBudget, Stopped
from control_plane.builder.callers import Persona
from control_plane.builder.checks import Transcript, Unjudgeable, Verdict
from control_plane.builder.schemas import OwnerLanguage
from core.config import languages
from core.config.schemas import AgentConfig
from core.engine.tools.builtins import BUILTIN_HANDLERS
from core.providers.base import Message
from core.sim.agent import Reply
from core.sim.call import SimCall
from core.sim.caller import PersonaCaller
from core.sim.line import SimLine
from core.sim.vtime import in_virtual_time

logger = logging.getLogger(__name__)

MAX_TURNS = 6
#: Simulated seconds. A call that gets here never ends.
CALL_LIMIT_S = 900.0
PRETEND = "Done. (This is a test call: nothing really happened. Go on as if it had.)"


class CallFailed(Exception):
    """The call could not be held or judged. Says nothing about the agent."""


@dataclass
class CallResult:
    transcript: Transcript
    verdict: Verdict
    cost_usd: float
    duration_s: float


class _Wire:
    """Shared by both ends of a call. When the model fails, it hangs up."""

    def __init__(self, budget: RunBudget) -> None:
        self.budget = budget
        self.line: SimLine | None = None
        self.error: BaseException | None = None

    async def ask(self, messages: list[dict[str, Any]], **options: Any) -> Any:
        try:
            return await self.budget.ask(messages, **options)
        except BaseException as exc:
            self.error = self.error or exc
            if self.line is not None:
                self.line.hang_up()
            raise


class _Agent:
    """An :class:`~core.sim.agent.AgentBrain`."""

    def __init__(self, wire: _Wire, config: AgentConfig) -> None:
        self.wire = wire
        self.temperature = config.temperature

    async def reply(self, messages: list[Message], tools: list[dict[str, Any]] | None) -> Reply:
        # Room for the hidden thinking of a reasoning model; the prompt keeps replies short.
        result = await self.wire.ask(
            [_wire_format(m) for m in messages], max_tokens=600, temperature=self.temperature, tools=tools or None
        )
        return Reply(result.text, tuple((c.name, c.arguments) for c in result.tool_calls))

    async def analyse(self, messages: list[Message]) -> str:
        return "{}"


class _Caller:
    """A :class:`~core.sim.caller.CallerMind`."""

    def __init__(self, wire: _Wire, config: AgentConfig, persona: Persona, language: str) -> None:
        self.wire = wire
        about = config.variables.get("business_description") or config.goal
        self.rules = f"""\
You play a person on a phone call with {config.variables.get("business_name") or config.name}. \
What they do: {about[:600]}
Who you are: {persona.character}
Speak {languages.get(language).name}. Say one short spoken line at a time, as on the phone, without stage directions. \
Never play the business's side. When you have what you want, or there is nothing more to say, answer only: HANGUP"""

    async def next_line(self, transcript: list[tuple[str, str]]) -> str | None:
        # From this side the agent is the other party.
        turns = [
            {"role": "user" if who == "agent" else "assistant", "content": text}
            for who, text in transcript
            if who in ("agent", "user")
        ]
        result = await self.wire.ask(
            [{"role": "system", "content": self.rules}, *(turns or [{"role": "user", "content": "(silence)"}])],
            max_tokens=400, temperature=0.8,
        )
        said = result.text.replace("HANGUP", "").strip()
        return said or None


def _wire_format(message: Message) -> dict[str, Any]:
    out: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.tool_calls:
        out["tool_calls"] = [
            {"id": c.id, "type": "function", "function": {"name": c.name, "arguments": json.dumps(c.arguments)}}
            for c in message.tool_calls
        ]
    if message.tool_call_id:
        out["tool_call_id"] = message.tool_call_id
    return out


async def _pretend(_arguments: dict[str, Any], _context: Any) -> str:
    return PRETEND


async def simulate(config: AgentConfig, persona: Persona, budget: RunBudget, reader: OwnerLanguage) -> CallResult:
    """Raises :class:`~control_plane.builder.budget.Stopped`, or :class:`CallFailed`."""
    budget.call_usd = 0.0
    wire = _Wire(budget)
    language = persona.language or config.language.input_language
    outside = {t.name for t in config.tools if t.kind != "builtin" or t.name not in BUILTIN_HANDLERS}
    config = config.model_copy(
        update={
            "tools": [
                t.model_copy(update={"kind": "builtin", "url": None, "connector_tool": None}) for t in config.tools
            ]
        }
    )

    def connect(_session: Any, line: SimLine) -> None:
        wire.line = line

    call = SimCall(
        config, _Agent(wire, config), PersonaCaller(_Caller(wire, config, persona, language),
                                                    max_turns=MAX_TURNS, language=language),
        direction="web", tools=dict.fromkeys(outside, _pretend), on_session=connect, analyse=False,
    )
    try:
        held = await in_virtual_time(call.run, limit_s=CALL_LIMIT_S)
    except asyncio.CancelledError:
        budget.interrupt()  # the call runs in a thread, which would hold up the exit
        raise
    except Exception as exc:  # noqa: BLE001
        _raise(budget, wire.error or exc)
    if wire.error is not None:
        _raise(budget, wire.error)

    transcript = [{"role": who, "text": text} for who, text in held.transcript if who in ("agent", "user")]
    if not any(line["role"] == "user" for line in transcript):
        raise CallFailed("nobody spoke")
    verdict = await _judge(config, persona, transcript, budget, reader)
    return CallResult(transcript, verdict, budget.call_usd, held.duration_s)


def _raise(budget: RunBudget, error: BaseException) -> None:
    if budget.stopped:
        raise Stopped(budget.stopped) from error
    raise CallFailed(type(error).__name__) from error


async def _judge(
    config: AgentConfig, persona: Persona, transcript: Transcript, budget: RunBudget, reader: OwnerLanguage
) -> Verdict:
    messages = checks.question(config, persona, transcript, reader)
    for attempt in (1, 2):
        try:
            reply = await budget.ask(
                messages, max_tokens=1_500, temperature=0.0 if attempt == 1 else 0.4,
                response_format={"type": "json_object"},
            )
            return checks.read_answer(reply.parsed, persona, checks.count(transcript, reader))
        except Stopped:
            raise
        except Unjudgeable as exc:
            logger.warning("quality check %s: unreadable verdict (%s)", budget.run_id, exc)
        except Exception as exc:  # noqa: BLE001 - the provider
            raise CallFailed(type(exc).__name__) from exc
    raise CallFailed("no verdict")
