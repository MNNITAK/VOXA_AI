"""Shared implementation for OpenAI-compatible chat completion APIs.

OpenAI, Groq and OpenRouter all speak the same wire format, so they share this
base and differ only in base URL, model catalogue and pricing. Adding another
OpenAI-compatible vendor (Together, Fireworks, DeepInfra, a local vLLM) is a
~20-line subclass.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from core.providers.base import (
    LLMDelta,
    LLMProvider,
    LLMResponse,
    Message,
    ProviderError,
    ToolCall,
    Usage,
)
from core.providers.http import HTTPClient

logger = logging.getLogger(__name__)


def to_wire(messages: list[Message]) -> list[dict[str, Any]]:
    """Convert engine messages to OpenAI chat format."""
    out: list[dict[str, Any]] = []
    for msg in messages:
        if msg.role == "tool":
            out.append(
                {"role": "tool", "tool_call_id": msg.tool_call_id, "content": msg.content}
            )
            continue

        entry: dict[str, Any] = {"role": msg.role, "content": msg.content}
        if msg.tool_calls:
            entry["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)},
                }
                for tc in msg.tool_calls
            ]
            # OpenAI rejects a null content alongside tool_calls on some models.
            entry["content"] = msg.content or None
        out.append(entry)
    return out


def to_wire_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    if not tools:
        return None
    return [{"type": "function", "function": t} for t in tools]


def _parse_args(raw: str, tool_name: str) -> dict[str, Any]:
    """Parse tool arguments, tolerating a model that emits malformed JSON.

    Returning ``{}`` beats raising: the tool sees empty args and can ask the
    caller to repeat, whereas an exception would drop the whole turn.
    """
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        logger.warning("malformed tool arguments for %s: %r", tool_name, raw[:200])
        return {}
    return parsed if isinstance(parsed, dict) else {"value": parsed}


class OpenAICompatibleLLM(LLMProvider):
    """Base for any ``/chat/completions`` provider."""

    #: Overridden by subclasses.
    base_url = "https://api.openai.com/v1"
    supports_json_mode = True
    follow_redirects = True

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._http = HTTPClient(
            self.id,
            base_url=kwargs.get("base_url") or self.base_url,
            total_timeout_s=120.0,
            follow_redirects=self.follow_redirects,
        )
        #: Tokens of the last streamed answer, if the provider said.
        self.last_usage: Usage | None = None

    def _headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.require_credential()}",
            "Content-Type": "application/json",
        }

    def _payload(
        self,
        messages: list[Message],
        *,
        temperature: float,
        max_tokens: int,
        tools: list[dict[str, Any]] | None,
        stream: bool,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": self.model,
            "messages": to_wire(messages),
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": stream,
        }
        if wire_tools := to_wire_tools(tools):
            payload["tools"] = wire_tools
            payload["tool_choice"] = "auto"
        if stream:
            # Usage is otherwise absent from streamed responses, which would
            # leave per-call cost attribution blind.
            payload["stream_options"] = {"include_usage": True}
        payload.update(self.options.get("extra_body", {}))
        return payload

    def _aside(self, chunk: dict[str, Any]) -> None:
        """A chunk that is no part of the answer, such as the usage at the end."""
        if usage := chunk.get("usage"):
            self.last_usage = Usage(
                prompt_tokens=int(usage.get("prompt_tokens") or 0),
                completion_tokens=int(usage.get("completion_tokens") or 0),
            )

    async def generate(
        self,
        messages: list[Message],
        *,
        temperature: float = 0.7,
        max_tokens: int = 250,
        tools: list[dict[str, Any]] | None = None,
        response_format: dict[str, Any] | None = None,
    ) -> LLMResponse:
        payload = self._payload(
            messages, temperature=temperature, max_tokens=max_tokens, tools=tools, stream=False
        )
        if response_format:
            payload["response_format"] = response_format
        data = await self._http.post_json("/chat/completions", payload, headers=self._headers())

        choices = data.get("choices") or []
        if not choices:
            raise ProviderError("no choices returned", provider=self.id)

        message = choices[0].get("message") or {}
        tool_calls = [
            ToolCall(
                id=tc.get("id", ""),
                name=(tc.get("function") or {}).get("name", ""),
                arguments=_parse_args(
                    (tc.get("function") or {}).get("arguments", ""),
                    (tc.get("function") or {}).get("name", ""),
                ),
            )
            for tc in (message.get("tool_calls") or [])
        ]

        usage_raw = data.get("usage") or {}
        return LLMResponse(
            text=message.get("content") or "",
            tool_calls=tool_calls,
            finish_reason=choices[0].get("finish_reason"),
            usage=Usage(
                prompt_tokens=int(usage_raw.get("prompt_tokens", 0)),
                completion_tokens=int(usage_raw.get("completion_tokens", 0)),
            ),
            model=data.get("model") or self.model or "",
            provider=self.id,
        )

    async def stream(
        self,
        messages: list[Message],
        *,
        temperature: float = 0.7,
        max_tokens: int = 250,
        tools: list[dict[str, Any]] | None = None,
    ) -> AsyncIterator[LLMDelta]:
        # Tool calls stream in fragments keyed by index; accumulate and emit
        # each one only once its arguments are complete.
        pending: dict[int, dict[str, str]] = {}
        self.last_usage = None

        async for event in self._http.stream_sse(
            "/chat/completions",
            self._payload(
                messages, temperature=temperature, max_tokens=max_tokens, tools=tools, stream=True
            ),
            headers=self._headers(),
        ):
            try:
                chunk = json.loads(event)
            except json.JSONDecodeError:
                continue

            choices = chunk.get("choices") or []
            if not choices:
                self._aside(chunk)
                continue

            choice = choices[0]
            delta = choice.get("delta") or {}

            if text := delta.get("content"):
                yield LLMDelta(text=text)

            for tc in delta.get("tool_calls") or []:
                index = int(tc.get("index", 0))
                slot = pending.setdefault(index, {"id": "", "name": "", "arguments": ""})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") or {}
                if fn.get("name"):
                    slot["name"] = fn["name"]
                if fn.get("arguments"):
                    slot["arguments"] += fn["arguments"]

            if finish := choice.get("finish_reason"):
                for slot in pending.values():
                    if slot["name"]:
                        yield LLMDelta(
                            tool_call=ToolCall(
                                id=slot["id"],
                                name=slot["name"],
                                arguments=_parse_args(slot["arguments"], slot["name"]),
                            )
                        )
                pending.clear()
                yield LLMDelta(finish_reason=finish)

    async def aclose(self) -> None:
        await self._http.aclose()
        await super().aclose()
