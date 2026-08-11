"""Tool / function calling.

Two kinds of tool exist:

* **Builtin** - call-control actions the engine implements itself (`end_call`,
  `transfer_call`) plus anything registered at runtime. These need access to the
  telephony layer, so the transport supplies handlers via :class:`CallControl`.
* **Webhook** - an operator-configured HTTP endpoint. This is what makes the
  platform useful without writing code: a non-technical user can point an agent
  at their CRM from the dashboard.

Tool execution is on the conversation's critical path - the caller is listening
to silence while it runs - so every tool has a hard timeout and failures return
a message the model can speak rather than raising.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Protocol

import aiohttp

from core.config.schemas import ToolConfig
from core.providers.base import ToolCall

logger = logging.getLogger(__name__)


@dataclass
class ToolResult:
    """Outcome of one tool invocation."""

    tool_call_id: str
    name: str
    #: String handed back to the model as the tool result.
    content: str
    ok: bool = True
    duration_ms: float = 0.0
    error: str | None = None
    #: Instructs the engine to hang up after speaking the next response.
    ends_call: bool = False
    #: Instructs the engine to stop the session immediately (transfer done).
    transfers_call: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)


class CallControl(Protocol):
    """Telephony actions the engine cannot perform on its own.

    Implemented by the transport layer (see ``worker/``), which owns the SIP
    participant and the room.
    """

    async def transfer(self, destination: str) -> bool: ...
    async def hangup(self) -> None: ...


#: ``(arguments, context) -> result string``
ToolHandler = Callable[[dict[str, Any], "ToolExecutionContext"], Awaitable[str]]


@dataclass
class ToolExecutionContext:
    """Everything a tool handler may need about the current call."""

    call_id: str
    phone_number: str | None = None
    agent_name: str = ""
    variables: dict[str, str] = field(default_factory=dict)
    call_control: CallControl | None = None
    metadata: dict[str, Any] = field(default_factory=dict)
    transfer_number: str | None = None


class ToolRegistry:
    """Resolves and executes the tools configured on an agent."""

    def __init__(
        self,
        tools: list[ToolConfig],
        context: ToolExecutionContext,
        *,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self.context = context
        self._configs = {t.name: t for t in tools if t.enabled}
        self._builtins: dict[str, ToolHandler] = dict(BUILTIN_HANDLERS)
        self._session = session
        self._owns_session = session is None

    # -- registration ------------------------------------------------------

    def register(self, name: str, handler: ToolHandler) -> None:
        """Add a runtime builtin (used by integrations and tests)."""
        self._builtins[name] = handler

    def schemas(self) -> list[dict[str, Any]]:
        """Function schemas to advertise to the LLM."""
        return [cfg.to_json_schema() for cfg in self._configs.values()]

    @property
    def names(self) -> list[str]:
        return list(self._configs)

    def filler_for(self, name: str) -> str | None:
        """Phrase to speak while this tool runs, keeping the line from going dead."""
        cfg = self._configs.get(name)
        return cfg.filler_phrase if cfg else None

    # -- execution ---------------------------------------------------------

    async def execute(self, call: ToolCall) -> ToolResult:
        """Run one tool call. Never raises."""
        started = time.perf_counter()
        cfg = self._configs.get(call.name)

        if cfg is None:
            # The model invented a tool, or config changed mid-call. Tell it
            # plainly so it recovers instead of retrying the same call.
            logger.warning("model called unknown tool %r", call.name)
            return ToolResult(
                tool_call_id=call.id,
                name=call.name,
                content=f"Error: no tool named '{call.name}' is available.",
                ok=False,
                error="unknown_tool",
                duration_ms=(time.perf_counter() - started) * 1000,
            )

        timeout_s = cfg.timeout_ms / 1000.0
        try:
            if cfg.kind == "webhook":
                content = await asyncio.wait_for(self._call_webhook(cfg, call.arguments), timeout_s)
            else:
                handler = self._builtins.get(call.name)
                if handler is None:
                    raise LookupError(f"builtin tool '{call.name}' has no handler")
                content = await asyncio.wait_for(handler(call.arguments, self.context), timeout_s)

        except asyncio.TimeoutError:
            logger.warning("tool %s timed out after %dms", call.name, cfg.timeout_ms)
            return ToolResult(
                tool_call_id=call.id,
                name=call.name,
                content="Error: that lookup took too long. Tell the caller you could not retrieve it right now.",
                ok=False,
                error="timeout",
                duration_ms=(time.perf_counter() - started) * 1000,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a tool must never kill a call
            logger.exception("tool %s failed", call.name)
            return ToolResult(
                tool_call_id=call.id,
                name=call.name,
                content=f"Error: {exc}. Tell the caller you could not complete that action.",
                ok=False,
                error=str(exc),
                duration_ms=(time.perf_counter() - started) * 1000,
            )

        return ToolResult(
            tool_call_id=call.id,
            name=call.name,
            content=content,
            duration_ms=(time.perf_counter() - started) * 1000,
            ends_call=call.name == "end_call",
            transfers_call=call.name == "transfer_call",
        )

    async def _call_webhook(self, cfg: ToolConfig, arguments: dict[str, Any]) -> str:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession()
            self._owns_session = True

        payload = {
            "tool": cfg.name,
            "arguments": arguments,
            "call": {
                "id": self.context.call_id,
                "phone_number": self.context.phone_number,
                "agent": self.context.agent_name,
            },
            "variables": self.context.variables,
        }
        headers = {"Content-Type": "application/json", **cfg.headers}

        async with self._session.post(str(cfg.url), json=payload, headers=headers) as resp:
            body = await resp.text()
            if resp.status >= 400:
                raise RuntimeError(f"webhook returned {resp.status}: {body[:200]}")

        # A JSON body with a `result` field is the documented contract; anything
        # else is passed through so simple endpoints returning plain text work.
        try:
            parsed = json.loads(body)
        except json.JSONDecodeError:
            return body[:2_000]
        if isinstance(parsed, dict) and "result" in parsed:
            return str(parsed["result"])[:2_000]
        return json.dumps(parsed)[:2_000]

    async def aclose(self) -> None:
        if self._owns_session and self._session and not self._session.closed:
            await self._session.close()


# --------------------------------------------------------------------------- #
#  Builtin handlers
# --------------------------------------------------------------------------- #


async def _end_call(arguments: dict[str, Any], ctx: ToolExecutionContext) -> str:
    """Hang up once the agent has finished its closing line."""
    reason = arguments.get("reason", "conversation complete")
    logger.info("call %s: agent ending call (%s)", ctx.call_id, reason)
    # Deliberately does not hang up here - the engine speaks the farewell
    # first, then closes. Hanging up now would clip the last sentence.
    return "The call will end after your closing message."


async def _transfer_call(arguments: dict[str, Any], ctx: ToolExecutionContext) -> str:
    destination = arguments.get("destination") or ctx.transfer_number
    if not destination:
        return "Error: no transfer destination is configured. Offer to take a message instead."

    if ctx.call_control is None:
        return "Error: transfers are not available on this call."

    ok = await ctx.call_control.transfer(str(destination))
    if not ok:
        return "Error: the transfer failed. Apologise and offer to take a message."
    return f"Transfer to {destination} started. Tell the caller you are connecting them now."


async def _get_current_time(arguments: dict[str, Any], ctx: ToolExecutionContext) -> str:
    """Models have no clock; without this they confidently invent dates."""
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    return f"Current UTC time is {now.strftime('%A, %d %B %Y at %H:%M')} UTC."


BUILTIN_HANDLERS: dict[str, ToolHandler] = {
    "end_call": _end_call,
    "transfer_call": _transfer_call,
    "get_current_time": _get_current_time,
}


#: Ready-made configs an operator can enable from the dashboard with one click.
BUILTIN_TOOL_CONFIGS: dict[str, ToolConfig] = {
    "end_call": ToolConfig(
        name="end_call",
        description=(
            "End the phone call. Use only when the conversation is genuinely "
            "finished or the caller asks to hang up."
        ),
        kind="builtin",
        parameters=[
            {
                "name": "reason",
                "type": "string",
                "description": "Short reason the call is ending.",
                "required": False,
            }
        ],  # type: ignore[list-item]
        filler_phrase=None,
    ),
    "transfer_call": ToolConfig(
        name="transfer_call",
        description=(
            "Transfer the caller to a human. Use when they explicitly ask for a "
            "person or the request is outside what you can handle."
        ),
        kind="builtin",
        parameters=[
            {
                "name": "destination",
                "type": "string",
                "description": "Phone number to transfer to. Omit to use the default.",
                "required": False,
            }
        ],  # type: ignore[list-item]
        filler_phrase="Let me connect you now.",
    ),
    "get_current_time": ToolConfig(
        name="get_current_time",
        description="Get the current date and time. Use before discussing scheduling.",
        kind="builtin",
        parameters=[],
        filler_phrase=None,
    ),
}
