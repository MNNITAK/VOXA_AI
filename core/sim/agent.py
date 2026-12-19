"""What the simulated agent LLM answers. Deterministic unless you supply another brain."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Protocol

from core.providers.base import Message


@dataclass(frozen=True)
class Reply:
    text: str = ""
    #: ``(tool name, arguments)``; executed by the engine's real tool registry.
    tools: tuple[tuple[str, dict[str, Any]], ...] = ()


class AgentBrain(Protocol):
    """Stands in for the agent's LLM. See ``control_plane.sim.live`` for a real one."""

    async def reply(self, messages: list[Message], tools: list[dict[str, Any]] | None) -> Reply: ...

    async def analyse(self, messages: list[Message]) -> str:
        """The post-call analysis prompt; returns the JSON the model would."""
        ...


@dataclass
class Rule:
    """When the caller's last line matches ``when``, say and/or call tools."""

    when: str
    say: str = ""
    tools: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    #: Spoken after the tools return. ``{result}`` is the last tool result.
    then: str = "Done."


@dataclass
class ScriptedAgent:
    """Rules first (first match wins), then ``replies`` in order, then ``fallback``."""

    replies: list[str] = field(default_factory=list)
    rules: list[Rule] = field(default_factory=list)
    fallback: str = "Okay."
    analysis: dict[str, Any] = field(default_factory=dict)
    #: Message lists received, one per generation.
    requests: list[list[Message]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self._next = 0
        self._then = "Done."

    async def reply(self, messages: list[Message], tools: list[dict[str, Any]] | None) -> Reply:
        self.requests.append(list(messages))
        if messages and messages[-1].role == "tool":
            return Reply(self._then.replace("{result}", messages[-1].content))
        said = next((m.content for m in reversed(messages) if m.role == "user"), "")
        for rule in self.rules:
            if re.search(rule.when, said, re.IGNORECASE):
                self._then = rule.then
                return Reply(rule.say, tuple(rule.tools))
        if self._next < len(self.replies):
            self._next += 1
            return Reply(self.replies[self._next - 1])
        return Reply(self.fallback)

    async def analyse(self, messages: list[Message]) -> str:
        return json.dumps({"summary": "Simulated call.", "outcome": "unknown", **self.analysis})
