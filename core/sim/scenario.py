"""Scenarios in YAML: an agent, a caller and what must be true afterwards.

See ``docs/SIM_HARNESS.md`` for the format and ``core/sim/scenarios`` for examples.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

from core.config.schemas import ToolConfig
from core.engine.events import EventType
from core.engine.tools import BUILTIN_TOOL_CONFIGS
from core.sim.agent import Rule, ScriptedAgent
from core.sim.call import SimCall, SimResult, sim_agent_config
from core.sim.caller import ScriptedCaller, parse_steps
from core.sim.line import Latency
from core.sim.personas import PERSONAS
from core.sim.vtime import run_virtual

SCENARIO_DIR = Path(__file__).parent / "scenarios"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RuleSpec(_Strict):
    when: str
    say: str = ""
    #: ``[{name: end_call, arguments: {...}}]``
    tools: list[dict[str, Any]] = []
    then: str = "Done."


class AgentSpec(_Strict):
    #: Fields of :class:`AgentConfig` to override.
    config: dict[str, Any] = {}
    #: Builtin tool names to enable.
    tools: list[str] = []
    replies: list[str] = []
    rules: list[RuleSpec] = []
    fallback: str = "Okay."
    analysis: dict[str, Any] = {}


class Expect(_Strict):
    ended_by: str | None = None
    status: str | None = None
    agent_says: list[str] = []
    agent_never_says: list[str] = []
    caller_lines: list[str] | None = None
    tools: list[str] | None = None
    transfers: list[str] | None = None
    dtmf: str | None = None
    language: str | None = None
    interruptions: int | None = None
    silence_prompts: int | None = None
    failovers: dict[str, int] | None = None
    max_response_ms: float | None = None
    max_duration_s: float | None = None


class Scenario(_Strict):
    name: str
    description: str = ""
    direction: str = "outbound"
    #: How long the phone rings before it is answered.
    ring_s: float = 0.0
    agent: AgentSpec = Field(default_factory=AgentSpec)
    #: Steps, or the name of a persona.
    caller: list[Any] | str
    latency: dict[str, float] = {}
    expect: Expect = Field(default_factory=Expect)

    @classmethod
    def load(cls, path: Path | str) -> Scenario:
        return cls.model_validate(yaml.safe_load(Path(path).read_text(encoding="utf-8")))

    def build(self, **kwargs: Any) -> SimCall:
        """The call, ready to run. ``kwargs`` go to :class:`SimCall`."""
        tools: list[ToolConfig] = [BUILTIN_TOOL_CONFIGS[name] for name in self.agent.tools]
        brain = ScriptedAgent(
            replies=list(self.agent.replies),
            rules=[
                Rule(r.when, r.say, [(t["name"], t.get("arguments", {})) for t in r.tools], r.then)
                for r in self.agent.rules
            ],
            fallback=self.agent.fallback,
            analysis=self.agent.analysis,
        )
        steps = PERSONAS[self.caller] if isinstance(self.caller, str) else self.caller
        return SimCall(
            sim_agent_config(**{"tools": tools, **self.agent.config}),
            brain,
            ScriptedCaller(parse_steps(steps)),
            **{"direction": self.direction, "latency": Latency(**self.latency), "ring_s": self.ring_s, **kwargs},
        )

    def run(self, **kwargs: Any) -> SimResult:
        """Run in virtual time from synchronous code."""
        return run_virtual(lambda: self.build(**kwargs).run())

    def check(self, result: SimResult) -> list[str]:
        """What did not hold, as readable sentences. Empty means the scenario passed."""
        want = self.expect
        problems: list[str] = []

        def equal(label: str, expected: Any, actual: Any) -> None:
            if expected is not None and expected != actual:
                problems.append(f"{label}: expected {expected!r}, got {actual!r}")

        spoken = "\n".join(result.lines("agent"))
        for pattern in want.agent_says:
            if not result.agent_said(pattern):
                problems.append(f"agent never said /{pattern}/; it said:\n{spoken}")
        for pattern in want.agent_never_says:
            if result.agent_said(pattern):
                problems.append(f"agent said forbidden /{pattern}/:\n{spoken}")

        equal("ended_by", want.ended_by, result.ended_by)
        equal("status", want.status, result.payload["status"])
        equal("caller_lines", want.caller_lines, result.lines("user"))
        equal("tools", want.tools, result.tools)
        equal("transfers", want.transfers, result.transfers)
        equal("dtmf", want.dtmf, result.dtmf)
        equal("language", want.language, result.payload["language"])
        equal("interruptions", want.interruptions, result.metrics["interruptions"])
        prompts = [
            e for e in result.of_type(EventType.SILENCE_TIMEOUT) if e.data.get("action") == "prompt"
        ]
        equal("silence_prompts", want.silence_prompts, len(prompts))
        equal("failovers", want.failovers, result.metrics["failovers"])

        worst = max(result.response_gaps_ms, default=0.0)
        if want.max_response_ms is not None and worst > want.max_response_ms:
            problems.append(f"slowest response {worst:.0f} ms > {want.max_response_ms:.0f} ms")
        if want.max_duration_s is not None and result.duration_s > want.max_duration_s:
            problems.append(f"call lasted {result.duration_s:.1f} s > {want.max_duration_s:.1f} s")
        return problems


def load_all(directory: Path = SCENARIO_DIR) -> list[Scenario]:
    return [Scenario.load(path) for path in sorted(directory.glob("*.yaml"))]
