"""Azure OpenAI and Azure AI Foundry, through the v1 chat completions API.

https://learn.microsoft.com/azure/ai-foundry/openai/api-version-lifecycle

``model`` is the name the owner gave a *deployment*, which need not say which model
it is. So what a model refuses (a temperature, a reasoning effort) is guessed from the
name and, where the guess is wrong, learned from its first refusal. The endpoint and
the deployments with their prices are the platform's, stored with the key.
"""

from __future__ import annotations

import logging
import os
import re
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlsplit

from core.config.enums import LLMProviderId, Modality
from core.providers.base import (
    LLMDelta,
    LLMResponse,
    Message,
    Pricing,
    ProviderAuthError,
    ProviderBadRequest,
    ProviderError,
    ProviderInfo,
    ProviderNotConfigured,
    ProviderRateLimited,
)
from core.providers.llm.openai_compat import OpenAICompatibleLLM
from core.providers.registry import register

logger = logging.getLogger(__name__)

#: The key goes to this host, so nothing else is accepted.
_HOST = re.compile(r"[a-z0-9][a-z0-9-]{0,62}\.(services\.ai|openai|cognitiveservices)\.azure\.com")
_DEPLOYMENT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
MAX_DEPLOYMENTS = 10
MAX_PRICE = 1_000.0
#: Counted for a deployment without a price: what the dearest common model costs.
UNKNOWN_PRICE = Pricing(per_1m_input_tokens=15.0, per_1m_output_tokens=120.0)

#: Deployments usually carry the model's name. These take no temperature …
_FIXED_TEMPERATURE = re.compile(r"(^|[-_.])(gpt-?5(?![.\d])|o[134](?!\d))", re.I)
#: … and these know no reasoning effort.
_NO_REASONING = re.compile(r"gpt-?(4|35|3\.5)|llama|mistral|phi-|cohere", re.I)
#: What an agent's ``extra_body`` may not set: it decides what an answer costs, or where it comes from.
_RESERVED = frozenset(
    "model messages stream stream_options max_tokens max_completion_tokens n data_sources service_tier "
    "web_search_options".split()
)
_EFFORTS = ("none", "minimal", "low", "medium", "high")

#: ``(base, deployment)`` → parameter → what to send instead; None leaves it out. Per process.
_LEARNED: dict[tuple[str, str], dict[str, str | None]] = {}


def base_of(endpoint: str) -> str:
    """The API base of the resource in whatever the Azure portal lets one copy. ValueError if it is none."""
    text = endpoint.strip()
    url = urlsplit(text if "://" in text else f"https://{text}")
    try:
        port = url.port
    except ValueError:
        port = -1
    host = (url.hostname or "").lower()
    if (
        url.scheme != "https" or port not in (None, 443) or "@" in url.netloc or not _HOST.fullmatch(host)
    ):
        raise ValueError(
            "The endpoint must be an https address of your Azure resource, ending in .services.ai.azure.com, "
            ".openai.azure.com or .cognitiveservices.azure.com."
        )
    return f"https://{host}/openai/v1"


def _price(value: Any) -> float | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool) or not isinstance(value, int | float) or not 0 < value <= MAX_PRICE:
        raise ValueError(f"A price is in US dollars per million tokens, above 0 and at most {MAX_PRICE:g}.")
    return float(value)


@register
class AzureLLM(OpenAICompatibleLLM):
    info = ProviderInfo(
        id=LLMProviderId.AZURE,
        name="Azure OpenAI",
        modality=Modality.LLM,
        # "azure" in the vault is the key of Azure Speech, another resource.
        credential_id="azure_openai",
        credential_keys=("AZURE_OPENAI_API_KEY",),
        supports_streaming=True,
        supports_tools=True,
        pricing={"default": UNKNOWN_PRICE},
        docs_url="https://learn.microsoft.com/azure/ai-foundry/openai/latest",
    )
    stored_options = ("endpoint", "deployments")
    # A redirect would take the ``api-key`` header along to wherever it points.
    follow_redirects = False

    def __init__(self, **kwargs: Any) -> None:
        endpoint = kwargs.get("endpoint") or os.getenv("AZURE_OPENAI_ENDPOINT") or ""
        self._misconfigured = ""
        try:
            base = base_of(endpoint)
        except ValueError as exc:
            base, self._misconfigured = "https://endpoint.invalid", str(exc)
        super().__init__(**{**kwargs, "base_url": base})
        self._base = base
        extra = self.options.get("extra_body")
        self.options["extra_body"] = (
            {k: v for k, v in extra.items() if k not in _RESERVED} if isinstance(extra, dict) else {}
        )
        self.deployments = [d["name"] for d in kwargs.get("deployments") or []]
        #: A key from the environment has no list.
        self._listed = kwargs.get("deployments") is not None
        self.model = self.model or next(iter(self.deployments), None)

    # -- options -------------------------------------------------------------

    @classmethod
    def clean_options(cls, options: dict[str, Any]) -> dict[str, Any]:
        deployments: list[dict[str, Any]] = []
        for item in options.get("deployments") or []:
            name = str(item.get("name") or "").strip() if isinstance(item, dict) else ""
            if not _DEPLOYMENT.fullmatch(name):
                raise ValueError(f"'{name[:80]}' is not the name of a deployment.")
            if any(d["name"] == name for d in deployments):
                raise ValueError(f"The deployment {name} is there twice.")
            prices = [_price(item.get(side)) for side in ("per_1m_input_tokens", "per_1m_output_tokens")]
            if prices.count(None) == 1:
                raise ValueError(f"Give both prices of {name}, or none.")
            deployments.append({"name": name, "per_1m_input_tokens": prices[0], "per_1m_output_tokens": prices[1]})
        if len(deployments) > MAX_DEPLOYMENTS:
            raise ValueError(f"At most {MAX_DEPLOYMENTS} deployments.")
        return {"endpoint": base_of(str(options.get("endpoint") or "")), "deployments": deployments}

    @classmethod
    def models_of(cls, options: dict[str, Any]) -> list[str]:
        return [d["name"] for d in options.get("deployments") or []]

    @classmethod
    def price(cls, model: str | None, options: dict[str, Any]) -> Pricing:
        deployments = options.get("deployments") or []
        found = next((d for d in deployments if d["name"] == model or not model), None)
        if not found or found.get("per_1m_input_tokens") is None:
            return UNKNOWN_PRICE
        return Pricing(
            per_1m_input_tokens=found["per_1m_input_tokens"], per_1m_output_tokens=found["per_1m_output_tokens"]
        )

    # -- requests ------------------------------------------------------------

    def _headers(self) -> dict[str, str]:
        if self._misconfigured:
            raise ProviderNotConfigured(self._misconfigured, provider=self.id)
        if not self.model:
            raise ProviderNotConfigured("no deployment is named", provider=self.id)
        if self._listed and self.model not in self.deployments:
            raise ProviderNotConfigured(
                f"the deployment '{self.model[:80]}' is not listed with the Azure key; an admin can add it on the "
                "keys page", provider=self.id,
            )
        return {"api-key": self.require_credential(), "Content-Type": "application/json"}

    def _payload(
        self, messages: list[Message], *, temperature: float, max_tokens: int,
        tools: list[dict[str, Any]] | None, stream: bool,
    ) -> dict[str, Any]:
        payload = super()._payload(
            messages, temperature=temperature, max_tokens=max_tokens, tools=tools, stream=stream
        )
        payload["max_completion_tokens"] = payload.pop("max_tokens")
        tuning = self._tuning(payload.pop("temperature", temperature))
        payload.pop("reasoning_effort", None)
        return {**payload, **tuning}

    def _tuning(self, temperature: float) -> dict[str, Any]:
        """The parameters that not every model takes, as this one takes them as far as we know."""
        name = self.model or ""
        effort = self.options.get("reasoning_effort")
        tuning: dict[str, Any] = {}
        if not _FIXED_TEMPERATURE.search(name):
            tuning["temperature"] = temperature
        if not _NO_REASONING.search(name):
            tuning["reasoning_effort"] = effort if effort in _EFFORTS else "none"
        learned = _LEARNED.get((self._base, name), {})
        return {
            parameter: learned.get(parameter, value) for parameter, value in tuning.items()
            if learned.get(parameter, value) is not None
        }

    def _learn(self, exc: ProviderError, sent: dict[str, Any]) -> bool:
        """From a refusal of ``sent``: whether asking again, with what is known now, may go better."""
        if exc.status != 400:
            return False
        text = str(exc)
        now = self._tuning(sent.get("temperature", 0.0))
        learned = _LEARNED.setdefault((self._base, self.model or ""), {})
        for parameter in ("reasoning_effort", "temperature"):
            if parameter not in text or parameter not in sent:
                continue
            if now.get(parameter) != sent[parameter]:
                return True  # a request made at the same time has learned it already
            # GPT-5 itself has no "none"; its least is "minimal".
            least = parameter == "reasoning_effort" and "'minimal'" in text and sent[parameter] != "minimal"
            learned[parameter] = "minimal" if least else None
            logger.info("azure %s refuses %s; sending %s", self.model, parameter, learned[parameter] or "none of it")
            return True
        return False

    def _explained(self, exc: ProviderError) -> ProviderError:
        """As an error that makes the chain go on with the next model at once."""
        if isinstance(exc, ProviderRateLimited):
            # Azure's limits are per minute: asking again now only costs the caller time.
            exc.retryable = False
        elif isinstance(exc, ProviderAuthError):
            return ProviderAuthError(
                f"Azure refused the key ({exc.status}). Key and endpoint must be of the same resource.",
                provider=self.id, status=exc.status,
            )
        elif exc.status == 404:
            return ProviderBadRequest(
                f"there is no deployment '{self.model}' at this endpoint", provider=self.id, status=404
            )
        elif exc.status == 400 and re.search("content_filter|content management policy", str(exc)):
            return self._filtered()
        return exc

    def _filtered(self) -> ProviderBadRequest:
        # Without a status: the same request without JSON mode would be refused too.
        return ProviderBadRequest("Azure's content filter refused this", provider=self.id)

    async def generate(self, messages: list[Message], **options: Any) -> LLMResponse:
        while True:
            sent = self._tuning(options.get("temperature", 0.7))
            try:
                response = await super().generate(messages, **options)
            except ProviderError as exc:
                if self._learn(exc, sent):
                    continue
                raise self._explained(exc) from None
            if response.finish_reason == "content_filter" and not (response.text or response.tool_calls):
                raise self._filtered()
            return response

    async def stream(self, messages: list[Message], **options: Any) -> AsyncIterator[LLMDelta]:
        said = False
        while True:
            sent = self._tuning(options.get("temperature", 0.7))
            try:
                async for delta in super().stream(messages, **options):
                    if delta.finish_reason == "content_filter" and not said:
                        raise self._filtered()
                    said = said or bool(delta.text or delta.tool_call)
                    yield delta
                return
            except ProviderError as exc:
                if not said and self._learn(exc, sent):
                    continue
                raise self._explained(exc) from None

    def _aside(self, chunk: dict[str, Any]) -> None:
        super()._aside(chunk)
        if error := chunk.get("error"):
            code = str(error.get("code") or "") if isinstance(error, dict) else ""
            if "content_filter" in code:
                raise self._filtered()
            raise ProviderError(f"Azure stopped the answer ({code or 'no reason given'})", provider=self.id)

    async def health_check(self) -> bool:
        """Asks every deployment for a word: a key that works says nothing about their names."""
        if not self.deployments and not self.model:
            raise ProviderNotConfigured("add at least one deployment", provider=self.id)
        failed = []
        chosen = self.model
        for name in self.deployments or [chosen]:
            self.model = name
            try:
                await self.generate([Message(role="user", content="Say ok.")], max_tokens=16)
            except ProviderAuthError:
                raise
            except ProviderError as exc:
                failed.append(f"{name}: {str(exc).removeprefix(f'[{self.id}] ')}")
        self.model = chosen
        if failed:
            raise ProviderError("; ".join(failed), provider=self.id)
        return True
