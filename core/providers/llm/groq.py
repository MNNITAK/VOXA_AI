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
        # First entry is load-bearing: `Provider.__init__` falls back to
        # `models[0]` when a link has no model set, and the dashboard lets an
        # agent be saved that way. It used to be `llama-3.3-70b-versatile`,
        # which Groq now 404s - so a blank model produced an agent that failed
        # every single turn and could only apologise. Whatever sits first here
        # has to be a model the account can actually call today.
        models=(
            "openai/gpt-oss-20b",
            "openai/gpt-oss-120b",
            "llama-3.1-8b-instant",
            "moonshotai/kimi-k2-instruct",
            "qwen/qwen3-32b",
        ),
        supports_streaming=True,
        supports_tools=True,
        pricing={
            "openai/gpt-oss-20b": Pricing(per_1m_input_tokens=0.10, per_1m_output_tokens=0.50),
            "openai/gpt-oss-120b": Pricing(per_1m_input_tokens=0.15, per_1m_output_tokens=0.75),
            "llama-3.1-8b-instant": Pricing(per_1m_input_tokens=0.05, per_1m_output_tokens=0.08),
            "default": Pricing(per_1m_input_tokens=0.59, per_1m_output_tokens=0.79),
        },
        docs_url="https://console.groq.com/docs/api-reference",
    )
