"""Anthropic Claude, via the official ``anthropic`` SDK.

Unlike the other adapters (raw HTTP through :mod:`core.providers.http`), this
one uses the vendor SDK: it handles the Messages API's streaming event protocol,
typed errors and retries better than we would by hand. SDK exceptions are mapped
onto our :class:`ProviderError` hierarchy so the failover chain treats it
identically to every other provider.

Two model-specific rules matter here, and getting either wrong is a hard 400:

**Sampling parameters are removed on the newest models.** Claude Opus 5, Opus
4.8/4.7, Sonnet 5 and Fable 5 reject ``temperature``. The agent config still has
a temperature slider (it applies to every other provider), so this adapter drops
it for those models rather than failing the call.

**Thinking must be switched off for voice.** On Claude Opus 5 extended thinking
is *on by default* - excellent for hard reasoning, fatal on a phone call, where
it would add seconds of silence before the first word. This adapter disables it
unless an operator explicitly asks otherwise.
"""

from __future__ import annotations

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
    ProviderAuthError,
    ProviderBadRequest,
    ProviderError,
    ProviderInfo,
    ProviderRateLimited,
    ProviderTimeout,
    ToolCall,
    Usage,
)
from core.providers.registry import register

logger = logging.getLogger(__name__)

#: Models that reject `temperature` / `top_p` / `top_k` outright.
_NO_SAMPLING_PARAMS = frozenset(
    {
        "claude-fable-5",
        "claude-mythos-5",
        "claude-opus-5",
        "claude-opus-4-8",
        "claude-opus-4-7",
        "claude-sonnet-5",
    }
)

#: Models where thinking runs unless explicitly disabled.
_THINKS_BY_DEFAULT = frozenset({"claude-opus-5"})

#: Models that reject an explicit `thinking: {"type": "disabled"}` - thinking is
#: always on, so they are unsuitable for a latency-critical voice turn.
_THINKING_ALWAYS_ON = frozenset({"claude-fable-5", "claude-mythos-5"})


@register
class AnthropicLLM(LLMProvider):
    info = ProviderInfo(
        id=LLMProviderId.ANTHROPIC,
        name="Anthropic Claude",
        modality=Modality.LLM,
        credential_keys=("ANTHROPIC_API_KEY",),
        models=(
            "claude-opus-5",
            "claude-sonnet-5",
            "claude-haiku-4-5",
            "claude-opus-4-8",
            "claude-sonnet-4-6",
        ),
        supports_streaming=True,
        supports_tools=True,
        pricing={
            "claude-opus-5": Pricing(per_1m_input_tokens=5.00, per_1m_output_tokens=25.00),
            "claude-opus-4-8": Pricing(per_1m_input_tokens=5.00, per_1m_output_tokens=25.00),
            "claude-sonnet-5": Pricing(per_1m_input_tokens=3.00, per_1m_output_tokens=15.00),
            "claude-sonnet-4-6": Pricing(per_1m_input_tokens=3.00, per_1m_output_tokens=15.00),
            "claude-haiku-4-5": Pricing(per_1m_input_tokens=1.00, per_1m_output_tokens=5.00),
            "default": Pricing(per_1m_input_tokens=3.00, per_1m_output_tokens=15.00),
        },
        docs_url="https://platform.claude.com/docs/en/api/messages",
    )

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._client: Any = None

    def _sdk(self) -> Any:
        """Lazily build the async client (binds to the running event loop)."""
        if self._client is None:
            try:
                from anthropic import AsyncAnthropic
            except ImportError as exc:  # pragma: no cover - dependency guard
                raise ProviderError(
                    "the 'anthropic' package is required for the Anthropic provider "
                    "(pip install anthropic)",
                    provider=self.id,
                ) from exc
            self._client = AsyncAnthropic(
                api_key=self.require_credential(),
                max_retries=0,  # our chain owns retry and failover policy
            )
        return self._client

    # -- request shaping ---------------------------------------------------

    def _model_id(self) -> str:
        return self.model or "claude-sonnet-5"

    def _extra_params(self, temperature: float) -> dict[str, Any]:
        """Model-dependent knobs: sampling params and thinking."""
        model = self._model_id()
        params: dict[str, Any] = {}

        if model not in _NO_SAMPLING_PARAMS:
            params["temperature"] = temperature
        elif temperature != 1.0:
            logger.debug("%s rejects temperature; dropping %.2f", model, temperature)

        if self.options.get("thinking"):
            # Operator explicitly opted in - honour it, and let them own the
            # latency consequence.
            params["thinking"] = {"type": "adaptive"}
        elif model in _THINKING_ALWAYS_ON:
            logger.warning(
                "%s always thinks and cannot be used for low-latency voice turns; "
                "expect multi-second pauses before the agent speaks",
                model,
            )
        elif model in _THINKS_BY_DEFAULT:
            # Accepted at effort `high` or below, which is the default.
            params["thinking"] = {"type": "disabled"}

        return params

    @staticmethod
    def _split_system(messages: list[Message]) -> tuple[str, list[Message]]:
        """Anthropic takes the system prompt as its own parameter."""
        system_parts = [m.content for m in messages if m.role == "system" and m.content]
        rest = [m for m in messages if m.role != "system"]
        return "\n\n".join(system_parts), rest

    @staticmethod
    def _to_wire(messages: list[Message]) -> list[dict[str, Any]]:
        """Convert to Anthropic content-block format.

        Consecutive tool results are merged into a single user message - the API
        requires all results for one assistant turn to arrive together.
        """
        wire: list[dict[str, Any]] = []

        for msg in messages:
            if msg.role == "tool":
                block = {
                    "type": "tool_result",
                    "tool_use_id": msg.tool_call_id or "",
                    "content": msg.content or "",
                }
                if wire and wire[-1]["role"] == "user" and isinstance(wire[-1]["content"], list):
                    wire[-1]["content"].append(block)
                else:
                    wire.append({"role": "user", "content": [block]})
                continue

            if msg.role == "assistant" and msg.tool_calls:
                blocks: list[dict[str, Any]] = []
                if msg.content:
                    blocks.append({"type": "text", "text": msg.content})
                blocks.extend(
                    {"type": "tool_use", "id": tc.id, "name": tc.name, "input": tc.arguments}
                    for tc in msg.tool_calls
                )
                wire.append({"role": "assistant", "content": blocks})
                continue

            # Empty content is rejected; skip rather than send a blank turn.
            if not msg.content:
                continue
            wire.append({"role": msg.role, "content": msg.content})

        return wire

    @staticmethod
    def _to_wire_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
        """Anthropic calls the schema field ``input_schema``, not ``parameters``."""
        if not tools:
            return None
        return [
            {
                "name": t["name"],
                "description": t.get("description", ""),
                "input_schema": t.get("parameters")
                or {"type": "object", "properties": {}, "required": []},
            }
            for t in tools
        ]

    def _build(
        self,
        messages: list[Message],
        *,
        temperature: float,
        max_tokens: int,
        tools: list[dict[str, Any]] | None,
    ) -> dict[str, Any]:
        system, conversation = self._split_system(messages)
        payload: dict[str, Any] = {
            "model": self._model_id(),
            "max_tokens": max_tokens,
            "messages": self._to_wire(conversation),
            **self._extra_params(temperature),
        }
        if system:
            payload["system"] = system
        if wire_tools := self._to_wire_tools(tools):
            payload["tools"] = wire_tools
        return payload

    # -- calls -------------------------------------------------------------

    async def generate(
        self,
        messages: list[Message],
        *,
        temperature: float = 0.7,
        max_tokens: int = 250,
        tools: list[dict[str, Any]] | None = None,
    ) -> LLMResponse:
        client = self._sdk()
        try:
            response = await client.messages.create(
                **self._build(
                    messages, temperature=temperature, max_tokens=max_tokens, tools=tools
                )
            )
        except Exception as exc:  # noqa: BLE001 - remapped below
            raise self._map_error(exc) from exc

        text_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        for block in response.content:
            if block.type == "text":
                text_parts.append(block.text)
            elif block.type == "tool_use":
                tool_calls.append(
                    ToolCall(id=block.id, name=block.name, arguments=dict(block.input or {}))
                )

        return LLMResponse(
            text="".join(text_parts),
            tool_calls=tool_calls,
            finish_reason=response.stop_reason,
            usage=Usage(
                prompt_tokens=response.usage.input_tokens,
                completion_tokens=response.usage.output_tokens,
            ),
            model=response.model,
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
        client = self._sdk()
        payload = self._build(
            messages, temperature=temperature, max_tokens=max_tokens, tools=tools
        )

        # Tool arguments stream as partial JSON fragments; buffer per block.
        current_tool: dict[str, Any] | None = None
        buffer = ""

        try:
            async with client.messages.stream(**payload) as stream:
                async for event in stream:
                    kind = getattr(event, "type", "")

                    if kind == "content_block_start":
                        block = event.content_block
                        if block.type == "tool_use":
                            current_tool = {"id": block.id, "name": block.name}
                            buffer = ""

                    elif kind == "content_block_delta":
                        delta = event.delta
                        if delta.type == "text_delta":
                            yield LLMDelta(text=delta.text)
                        elif delta.type == "input_json_delta":
                            buffer += delta.partial_json

                    elif kind == "content_block_stop":
                        if current_tool is not None:
                            import json

                            try:
                                args = json.loads(buffer) if buffer.strip() else {}
                            except json.JSONDecodeError:
                                logger.warning(
                                    "malformed tool arguments for %s: %r",
                                    current_tool["name"],
                                    buffer[:200],
                                )
                                args = {}
                            yield LLMDelta(
                                tool_call=ToolCall(
                                    id=current_tool["id"],
                                    name=current_tool["name"],
                                    arguments=args if isinstance(args, dict) else {},
                                )
                            )
                            current_tool = None
                            buffer = ""

                    elif kind == "message_delta":
                        if reason := getattr(event.delta, "stop_reason", None):
                            yield LLMDelta(finish_reason=reason)
        except Exception as exc:  # noqa: BLE001 - remapped below
            raise self._map_error(exc) from exc

    # -- error mapping -----------------------------------------------------

    def _map_error(self, exc: Exception) -> ProviderError:
        """Translate SDK exceptions into our failover-aware hierarchy."""
        if isinstance(exc, ProviderError):
            return exc

        try:
            import anthropic
        except ImportError:  # pragma: no cover
            return ProviderError(str(exc), provider=self.id)

        if isinstance(exc, anthropic.AuthenticationError | anthropic.PermissionDeniedError):
            return ProviderAuthError(str(exc), provider=self.id)
        if isinstance(exc, anthropic.RateLimitError):
            return ProviderRateLimited(str(exc), provider=self.id)
        if isinstance(exc, anthropic.APITimeoutError):
            return ProviderTimeout(str(exc), provider=self.id)
        if isinstance(exc, anthropic.BadRequestError | anthropic.NotFoundError):
            # Usually a model/parameter mismatch - retrying elsewhere is right,
            # retrying here is not.
            return ProviderBadRequest(str(exc), provider=self.id, status=exc.status_code)
        if isinstance(exc, anthropic.APIStatusError):
            return ProviderError(str(exc), provider=self.id, status=exc.status_code)
        if isinstance(exc, anthropic.APIConnectionError):
            return ProviderError(f"connection failed: {exc}", provider=self.id)
        return ProviderError(repr(exc), provider=self.id)

    async def health_check(self) -> bool:
        if not self.credential:
            return False
        try:
            await self._sdk().models.list(limit=1)
            return True
        except Exception:  # noqa: BLE001
            return False

    async def aclose(self) -> None:
        if self._client is not None:
            try:
                await self._client.close()
            except Exception:  # noqa: BLE001
                logger.debug("anthropic client close failed", exc_info=True)
            self._client = None
        await super().aclose()
