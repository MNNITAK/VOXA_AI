"""OpenAI chat completions."""

from __future__ import annotations

from core.config.enums import LLMProviderId, Modality
from core.providers.base import Pricing, ProviderError, ProviderInfo
from core.providers.llm.openai_compat import OpenAICompatibleLLM
from core.providers.registry import register


@register
class OpenAILLM(OpenAICompatibleLLM):
    base_url = "https://api.openai.com/v1"

    info = ProviderInfo(
        id=LLMProviderId.OPENAI,
        name="OpenAI",
        modality=Modality.LLM,
        credential_keys=("OPENAI_API_KEY",),
        models=("gpt-4o-mini", "gpt-4o", "gpt-4.1-mini", "gpt-4.1", "o4-mini"),
        supports_streaming=True,
        supports_tools=True,
        pricing={
            "gpt-4o-mini": Pricing(per_1m_input_tokens=0.15, per_1m_output_tokens=0.60),
            "gpt-4o": Pricing(per_1m_input_tokens=2.50, per_1m_output_tokens=10.00),
            "gpt-4.1-mini": Pricing(per_1m_input_tokens=0.40, per_1m_output_tokens=1.60),
            "gpt-4.1": Pricing(per_1m_input_tokens=2.00, per_1m_output_tokens=8.00),
            "default": Pricing(per_1m_input_tokens=0.15, per_1m_output_tokens=0.60),
        },
        docs_url="https://platform.openai.com/docs/api-reference/chat",
    )

    async def health_check(self) -> bool:
        if not self.credential:
            return False
        try:
            await self._http.get_json("/models", headers=self._headers())
            return True
        except ProviderError:
            return False
