"""Tool / function calling.

Three kinds of tool exist:

* **Builtin** - call-control actions the engine implements itself (`end_call`,
  `transfer_call`) plus anything registered at runtime. These need access to the
  telephony layer, so the transport supplies handlers via :class:`CallControl`.
* **Webhook** - an operator-configured HTTP endpoint. This is what makes the
  platform useful without writing code: a non-technical user can point an agent
  at their CRM from the dashboard.
* **Connector** - a tool of the workspace's connected accounts. The worker holds
  no connector credentials, so execution is delegated to a dispatcher that the
  worker installs (:mod:`core.engine.tools.bridge`).

Tool execution is on the conversation's critical path - the caller is listening
to silence while it runs - so every tool has a hard timeout and failures return
a message the model can speak rather than raising.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import aiohttp

from core.config.schemas import ToolConfig
from core.config.tool_names import ToolNameMap
from core.engine.tools.builtins import BUILTIN_HANDLERS
from core.engine.tools.context import (
    ConnectorDispatcher,
    ToolExecutionContext,
    ToolHandler,
    ToolResult,
)
from core.providers.base import ToolCall

logger = logging.getLogger("core.engine.tools")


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
        #: The model sees and calls the LLM-safe names; everything else (events,
        #: webhook payloads, the connector executor) uses the configured ones.
        self._names = ToolNameMap(self._configs)
        self._builtins: dict[str, ToolHandler] = dict(BUILTIN_HANDLERS)
        self._connector_dispatcher: ConnectorDispatcher | None = None
        self._session = session
        self._owns_session = session is None

    # -- registration ------------------------------------------------------

    def register(self, name: str, handler: ToolHandler) -> None:
        """Add a runtime builtin (used by integrations and tests)."""
        self._builtins[name] = handler

    def set_connector_dispatcher(self, dispatcher: ConnectorDispatcher | None) -> None:
        """Install what runs ``kind="connector"`` tools. Without one they fail, never fall back."""
        self._connector_dispatcher = dispatcher

    def schemas(self) -> list[dict[str, Any]]:
        """Function schemas to advertise to the LLM."""
        return [
            cfg.to_json_schema(llm_name=self._names.to_llm(name))
            for name, cfg in self._configs.items()
        ]

    def configured_name(self, llm_name: str) -> str:
        """The configured name of the tool the model called (itself if unknown)."""
        return self._names.to_original(llm_name) or llm_name

    @property
    def names(self) -> list[str]:
        return list(self._configs)

    def filler_for(self, name: str) -> str | None:
        """Phrase to speak while this tool runs, keeping the line from going dead."""
        cfg = self._configs.get(self.configured_name(name))
        return cfg.filler_phrase if cfg else None

    # -- execution ---------------------------------------------------------

    async def execute(self, call: ToolCall) -> ToolResult:
        """Run one tool call. Never raises."""
        started = time.perf_counter()
        cfg = self._configs.get(self.configured_name(call.name))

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
            elif cfg.kind == "connector":
                if self._connector_dispatcher is None:
                    raise LookupError(f"connector tool '{call.name}' is not available on this call")
                content = await asyncio.wait_for(
                    self._connector_dispatcher(cfg, call.arguments, self.context), timeout_s
                )
            elif cfg.kind == "builtin":
                handler = self._builtins.get(cfg.name)
                if handler is None:
                    raise LookupError(f"builtin tool '{call.name}' has no handler")
                content = await asyncio.wait_for(handler(call.arguments, self.context), timeout_s)
            else:
                raise LookupError(f"tool '{call.name}' has unsupported kind {cfg.kind!r}")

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
            # By configured name, and never for a connector tool: "end.call"
            # may be advertised as "end_call".
            ends_call=cfg.kind != "connector" and cfg.name == "end_call",
            # A transfer that did not happen is reported to the model as text.
            transfers_call=(
                cfg.kind != "connector"
                and cfg.name == "transfer_call"
                and not content.startswith("Error:")
            ),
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
