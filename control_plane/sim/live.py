"""Real-LLM callers and agents for nightly runs. **Off unless ``SIM_LIVE_LLM=1``.**

Every request goes through :class:`MeteredLLM`, so workspace caps and pools
apply and the spend is in the ledger. On top of that a :class:`LiveBudget` stops
the run at ``SIM_NIGHTLY_USD``.
"""

from __future__ import annotations

import json
import os
from typing import Any

from control_plane.metering.llm import LLMResult, MeteredLLM
from core.config.settings import get_settings
from core.providers.base import Message
from core.sim.agent import Reply
from core.sim.vtime import real_io


class LiveLLMDisabled(RuntimeError):
    """A real-LLM simulation was attempted without opting in."""


class LiveBudgetSpent(RuntimeError):
    """The run reached its dollar limit."""


class LiveBudget:
    """One run's allowance, shared by its persona and its agent."""

    def __init__(self, limit_usd: float | None = None) -> None:
        if os.environ.get("SIM_LIVE_LLM") != "1":
            raise LiveLLMDisabled("set SIM_LIVE_LLM=1 to let simulated calls use a real LLM")
        self.limit_usd = get_settings().sim_nightly_usd if limit_usd is None else limit_usd
        self.spent_usd = 0.0

    async def ask(self, llm: MeteredLLM, messages: list[dict[str, Any]], **kwargs: Any) -> LLMResult:
        if self.spent_usd >= self.limit_usd:
            raise LiveBudgetSpent(f"spent ${self.spent_usd:.2f} of ${self.limit_usd:.2f}")
        with real_io():
            result = await llm.generate(messages, **kwargs)
        self.spent_usd += result.cost_usd
        return result


class LivePersona:
    """A :class:`~core.sim.caller.CallerMind`: an LLM playing the caller."""

    def __init__(self, llm: MeteredLLM, budget: LiveBudget, *, character: str) -> None:
        self.llm = llm
        self.budget = budget
        self.character = character

    async def next_line(self, transcript: list[tuple[str, str]]) -> str | None:
        rules = (
            "You are the person who answered a phone call. Stay in character and reply with one "
            "short spoken line, no stage directions. Reply HANGUP to end the call.\n"
            f"Character: {self.character}"
        )
        # From the caller's side the agent is the other party.
        turns = [
            {"role": "user" if who == "agent" else "assistant", "content": text}
            for who, text in transcript
            if who in ("agent", "user")
        ]
        result = await self.budget.ask(
            self.llm, [{"role": "system", "content": rules}, *turns], max_tokens=80, temperature=0.9
        )
        said = result.text.strip()
        return None if not said or "HANGUP" in said else said


class LiveAgent:
    """An :class:`~core.sim.agent.AgentBrain` backed by a real model."""

    def __init__(self, llm: MeteredLLM, budget: LiveBudget, *, max_tokens: int = 200) -> None:
        self.llm = llm
        self.budget = budget
        self.max_tokens = max_tokens

    async def reply(self, messages: list[Message], tools: list[dict[str, Any]] | None) -> Reply:
        result = await self.budget.ask(
            self.llm, [_to_openai(m) for m in messages], max_tokens=self.max_tokens, tools=tools or None
        )
        return Reply(result.text, tuple((c.name, c.arguments) for c in result.tool_calls))

    async def analyse(self, messages: list[Message]) -> str:
        result = await self.budget.ask(
            self.llm, [_to_openai(m) for m in messages], max_tokens=600, temperature=0.0
        )
        return result.text


def _to_openai(message: Message) -> dict[str, Any]:
    out: dict[str, Any] = {"role": message.role, "content": message.content}
    if message.tool_calls:
        out["tool_calls"] = [
            {
                "id": call.id,
                "type": "function",
                "function": {"name": call.name, "arguments": json.dumps(call.arguments)},
            }
            for call in message.tool_calls
        ]
    if message.tool_call_id:
        out["tool_call_id"] = message.tool_call_id
    return out
