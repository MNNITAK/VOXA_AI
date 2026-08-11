"""Groq — OpenAI-compatible, very low time-to-first-token.

The fastest option here by a wide margin, which is exactly what a phone call
needs. Worth considering as primary for latency-critical agents even though the
frontier models are more capable.
"""

from __future__ import annotations

from core.config.enums import LLMProviderId, Modality
from core.providers.base import Pricing, ProviderInfo
from core.providers.llm.openai_compat import OpenAICompatibleLLM
from core.providers.registry import register


@register
class GroqLLM(OpenAICompatibleLLM):
    base_url = "https://api.groq.com/openai/v1"

    info = ProviderInfo(
        id=LLMProviderId.GROQ,
        name="Groq",
        modality=Modality.LLM,
        credential_keys=("GROQ_API_KEY",),
        models=(
            "llama-3.3-70b-versatile",
            "llama-3.1-8b-instant",
            "moonshotai/kimi-k2-instruct",
            "qwen/qwen3-32b",
        ),
        supports_streaming=True,
        supports_tools=True,
        pricing={
            "llama-3.3-70b-versatile": Pricing(per_1m_input_tokens=0.59, per_1m_output_tokens=0.79),
            "llama-3.1-8b-instant": Pricing(per_1m_input_tokens=0.05, per_1m_output_tokens=0.08),
            "default": Pricing(per_1m_input_tokens=0.59, per_1m_output_tokens=0.79),
        },
        docs_url="https://console.groq.com/docs/api-reference",
    )
