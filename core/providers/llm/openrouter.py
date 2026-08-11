"""OpenRouter — a single key fronting hundreds of models.

Useful as the last link in an LLM chain: if every direct vendor is down,
OpenRouter can usually still route the request somewhere. Its own model ids are
namespaced (``anthropic/claude-sonnet-5``), so ``models`` here is a starting
list rather than an exhaustive one - free-text entry is supported in the
dashboard.
"""

from __future__ import annotations

from typing import Any

from core.config.enums import LLMProviderId, Modality
from core.providers.base import Pricing, ProviderInfo
from core.providers.llm.openai_compat import OpenAICompatibleLLM
from core.providers.registry import register


@register
class OpenRouterLLM(OpenAICompatibleLLM):
    base_url = "https://openrouter.ai/api/v1"

    info = ProviderInfo(
        id=LLMProviderId.OPENROUTER,
        name="OpenRouter",
        modality=Modality.LLM,
        credential_keys=("OPENROUTER_API_KEY",),
        models=(
            "anthropic/claude-sonnet-5",
            "openai/gpt-4o-mini",
            "google/gemini-2.5-flash",
            "meta-llama/llama-3.3-70b-instruct",
            "deepseek/deepseek-chat",
        ),
        supports_streaming=True,
        supports_tools=True,
        # Cost varies per routed model; OpenRouter reports actual spend in its
        # own dashboard. This is a mid-range placeholder for our estimator.
        pricing={"default": Pricing(per_1m_input_tokens=0.50, per_1m_output_tokens=1.50)},
        docs_url="https://openrouter.ai/docs",
    )

    def _headers(self) -> dict[str, str]:
        headers = super()._headers()
        # OpenRouter uses these for attribution in its rankings; harmless but
        # they make traffic identifiable in their dashboard.
        headers["HTTP-Referer"] = self.options.get("referer", "https://localhost")
        headers["X-Title"] = self.options.get("app_title", "Voice OS")
        return headers

    def _payload(self, *args: Any, **kwargs: Any) -> dict[str, Any]:
        payload = super()._payload(*args, **kwargs)
        # Let OpenRouter fail over between upstream hosts for the same model -
        # a second layer of resilience underneath our own chain.
        payload.setdefault("route", "fallback")
        return payload
