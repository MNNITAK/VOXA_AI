"""Google Gemini via the Generative Language REST API.

Gemini uses ``contents``/``parts`` rather than the OpenAI message shape, and
calls the assistant role ``model``, so it gets its own adapter rather than
subclassing the OpenAI-compatible base.
"""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator
from typing import Any

from core.config.enums import LLMProviderId, Modality
from core.providers.base import (
    LLMDelta,
    LLMProvider,
    LLMResponse,
    Message,
    Pricing,
    ProviderError,
    ProviderInfo,
    ToolCall,
    Usage,
)
from core.providers.http import HTTPClient, path_segment
from core.providers.registry import register

logger = logging.getLogger(__name__)

_BASE = "https://generativelanguage.googleapis.com/v1beta"


@register
class GeminiLLM(LLMProvider):
    info = ProviderInfo(
        id=LLMProviderId.GEMINI,
        name="Google Gemini",
        modality=Modality.LLM,
        credential_keys=("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        models=("gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-pro", "gemini-2.0-flash"),
        supports_streaming=True,
        supports_tools=True,
        pricing={
            "gemini-2.5-flash": Pricing(per_1m_input_tokens=0.30, per_1m_output_tokens=2.50),
            "gemini-2.5-flash-lite": Pricing(per_1m_input_tokens=0.10, per_1m_output_tokens=0.40),
            "gemini-2.5-pro": Pricing(per_1m_input_tokens=1.25, per_1m_output_tokens=10.00),
            "default": Pricing(per_1m_input_tokens=0.30, per_1m_output_tokens=2.50),
        },
        docs_url="https://ai.google.dev/api/generate-content",
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._http = HTTPClient(self.id, base_url=_BASE, total_timeout_s=120.0)

    # -- request shaping ---------------------------------------------------

    @staticmethod
    def _to_wire(messages: list[Message]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
        """Return ``(system_instruction, contents)``."""
        system_parts = [m.content for m in messages if m.role == "system" and m.content]
        system = (
            {"parts": [{"text": "\n\n".join(system_parts)}]} if system_parts else None
        )

        contents: list[dict[str, Any]] = []
        for msg in messages:
            if msg.role == "system":
                continue

            if msg.role == "tool":
                contents.append(
                    {
                        "role": "user",
                        "parts": [
                            {
                                "functionResponse": {
                                    # Gemini keys results by function *name*,
                                    # not by an opaque call id.
                                    "name": msg.tool_call_id or "",
                                    "response": {"result": msg.content},
                                }
                            }
                        ],
                    }
                )
                continue

            role = "model" if msg.role == "assistant" else "user"
            parts: list[dict[str, Any]] = []
            if msg.content:
                parts.append({"text": msg.content})
            parts.extend(
                {"functionCall": {"name": tc.name, "args": tc.arguments}} for tc in msg.tool_calls
            )
            if parts:
                contents.append({"role": role, "parts": parts})

        return system, contents

    @staticmethod
    def _to_wire_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
        if not tools:
            return None
        return [
            {
                "functionDeclarations": [
                    {
                        "name": t["name"],
                        "description": t.get("description", ""),
                        "parameters": t.get("parameters")
                        or {"type": "object", "properties": {}},
                    }
                    for t in tools
                ]
            }
        ]

    def _payload(
        self,
        messages: list[Message],
        *,
        temperature: float,
        max_tokens: int,
        tools: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        system, contents = self._to_wire(messages)
        payload: dict[str, Any] = {
            "contents": contents,
            "generationConfig": {
                "temperature": temperature,
                "maxOutputTokens": max_tokens,
            },
        }
        if system:
            payload["systemInstruction"] = system
        if wire_tools := self._to_wire_tools(tools):
            payload["tools"] = wire_tools

        # 2.5 models think by default, which adds seconds before the first
        # token - unacceptable on a live call. Disable unless opted in.
        model = self.model or ""
        if model.startswith("gemini-2.5") and not self.options.get("thinking"):
            payload["generationConfig"]["thinkingConfig"] = {"thinkingBudget": 0}

        return payload

    @staticmethod
    def _parse_candidate(data: dict[str, Any]) -> tuple[str, list[ToolCall], str | None]:
        candidates = data.get("candidates") or []
        if not candidates:
            return "", [], None

        candidate = candidates[0]
        parts = (candidate.get("content") or {}).get("parts") or []
        text = "".join(p.get("text", "") for p in parts if "text" in p)
        calls = [
            ToolCall(
                id=p["functionCall"].get("name", ""),
                name=p["functionCall"].get("name", ""),
                arguments=dict(p["functionCall"].get("args") or {}),
            )
            for p in parts
            if "functionCall" in p
        ]
        return text, calls, candidate.get("finishReason")

    # -- calls -------------------------------------------------------------

    async def generate(
        self,
        messages: list[Message],
        *,
        temperature: float = 0.7,
        max_tokens: int = 250,
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        key = self.require_credential()
        model = path_segment(self.model or "gemini-2.5-flash", what="model", provider=self.id)

        data = await self._http.post_json(
            f"/models/{model}:generateContent?key={key}",
            self._payload(messages, temperature=temperature, max_tokens=max_tokens, tools=tools),
        )

        text, calls, finish = self._parse_candidate(data)
        usage_raw = data.get("usageMetadata") or {}
        return LLMResponse(
            text=text,
            tool_calls=calls,
            finish_reason=finish,
            usage=Usage(
                prompt_tokens=int(usage_raw.get("promptTokenCount", 0)),
                completion_tokens=int(usage_raw.get("candidatesTokenCount", 0)),
            ),
            model=model,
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
        key = self.require_credential()
        model = path_segment(self.model or "gemini-2.5-flash", what="model", provider=self.id)

        async for event in self._http.stream_sse(
            f"/models/{model}:streamGenerateContent?alt=sse&key={key}",
            self._payload(messages, temperature=temperature, max_tokens=max_tokens, tools=tools),
        ):
            try:
                chunk = json.loads(event)
            except json.JSONDecodeError:
                continue

            text, calls, finish = self._parse_candidate(chunk)
            if text:
                yield LLMDelta(text=text)
            for call in calls:
                yield LLMDelta(tool_call=call)
            if finish:
                yield LLMDelta(finish_reason=finish)

    async def health_check(self) -> bool:
        if not self.credential:
            return False
        try:
            await self._http.get_json(f"/models?key={self.credential}")
            return True
        except ProviderError:
            return False

    async def aclose(self) -> None:
        await self._http.aclose()
        await super().aclose()
