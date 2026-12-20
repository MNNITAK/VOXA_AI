"""``MeteredLLM``: the one way the control plane calls an LLM (ARCHITECTURE A11, §6.7). Interface frozen in W0-1.

Every control-plane LLM call - post-call analysis, lead scoring, builder
drafts, fact sheets, the deferred planner, the timeparse fallback, ingest
summaries, sims and LLM personas - goes through
``MeteredLLM(scope, pool).generate(...)``. Before the call it books a
conservative estimate from ``max_tokens`` in ``usage_ledger``
(``source_kind='llm'``, ``source_id=request_id``), if the workspace's cap and the
global pool have room for it; after it, the actual cost replaces the estimate.
Requests made at the same moment see each other's estimates
(:mod:`control_plane.metering.pools`). Using provider chains directly outside
``metering/`` and the worker is banned (``scripts/lint_bans.py``).
"""

from __future__ import annotations

import json
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import core.providers  # noqa: F401 - registers the adapters
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.crypto import decrypt
from control_plane.db.locks import lock_lines
from control_plane.db.models import PLATFORM_WORKSPACE_ID, Credential, UsageLedger
from control_plane.db.session import session_scope
from control_plane.metering import brakes, pools
from control_plane.metering.ledger import upsert_usage
from control_plane.metering.pools import BudgetExceeded
from control_plane.tenancy.scope import Scope, SystemScope
from core.config.enums import Modality, UsageCategory, UsagePool, UsageSourceKind
from core.config.schemas import ProviderChain, ProviderLink
from core.config.settings import get_settings
from core.providers.base import Message, ProviderError, ToolCall, Usage
from core.providers.chain import ProviderChainRuntime
from core.providers.registry import (
    ChainedCredentialResolver,
    DictCredentialResolver,
    EnvCredentialResolver,
    build_llm_chain,
    get_class,
    key_id,
)
from core.utils.clock import Clock, system_clock

logger = logging.getLogger(__name__)

#: Wall-clock limit for one request, retries included.
TIMEOUT_MS = 30_000
#: UTF-8 bytes per token, deliberately low: Hindi runs at about 3, English at 4.
_BYTES_PER_TOKEN = 2.5
_JSON_OBJECT = re.compile(r"\{[\s\S]*\}")


@dataclass(frozen=True)
class LLMResult:
    text: str
    model: str
    request_id: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    #: Parsed JSON when ``response_format`` asked for it.
    parsed: Any = None
    #: Calls the model asked for when ``tools`` were offered; ``text`` may be empty then.
    tool_calls: tuple[ToolCall, ...] = ()
    raw: dict[str, Any] = field(default_factory=dict, compare=False)


def _message(message: dict[str, Any]) -> Message:
    """An OpenAI-style dict as the adapters' own message."""
    content = message.get("content") or ""
    if isinstance(content, list):
        content = "\n".join(str(part.get("text", "")) for part in content if part.get("type") == "text")
    calls = []
    for call in message.get("tool_calls") or []:
        function = call.get("function") or {}
        arguments = function.get("arguments") or {}
        calls.append(
            ToolCall(
                id=call.get("id", ""),
                name=function.get("name", ""),
                arguments=json.loads(arguments) if isinstance(arguments, str) else arguments,
            )
        )
    return Message(
        role=message["role"], content=content, tool_calls=calls, tool_call_id=message.get("tool_call_id")
    )


def _parse_json(text: str) -> Any:
    """The JSON object in a reply, fenced or not; None when there is none."""
    match = _JSON_OBJECT.search(text or "")
    try:
        return json.loads(match.group(0)) if match else None
    except json.JSONDecodeError:
        return None


async def _generate(
    adapter: Any, response_format: dict[str, Any] | None, messages: list[Message], **options: Any
) -> Any:
    """In JSON mode if it was asked for and the provider has one."""
    if not response_format or not getattr(adapter, "supports_json_mode", False):
        return await adapter.generate(messages, **options)
    try:
        return await adapter.generate(messages, response_format=response_format, **options)
    except ProviderError as exc:
        if exc.status != 400:
            raise
        # Not every model has the mode, and Groq refuses its own answer if it is not valid JSON.
        logger.info("%s refused JSON mode; asking without it", adapter.id)
        return await adapter.generate(messages, **options)


class MeteredLLM:
    """A budget-checked, ledger-writing LLM client bound to one scope and pool.

    ``pool`` is the budget the spend draws from: ``self`` for personal
    features, ``sandbox`` / ``approved`` by workspace trust, ``platform`` for
    verification and admin work (§6.7).

    **Who is charged** (:attr:`charged_workspace_id`): a tenant
    :class:`~control_plane.tenancy.scope.Scope` is charged itself. A
    :class:`~control_plane.tenancy.scope.SystemScope` has no tenant, so its
    spend goes to the ``platform`` workspace and only the ``platform`` pool is
    accepted. A job working for a tenant must enter ``with_scope(row.workspace_id)``
    first; asking for another pool in system scope raises rather than hiding
    tenant spend in the platform's ledger.
    """

    def __init__(
        self,
        scope: Scope | SystemScope,
        pool: UsagePool,
        *,
        model: str | None = None,
        purpose: str = "generic",
        clock: Clock = system_clock,
    ) -> None:
        if isinstance(scope, SystemScope) and pool != UsagePool.PLATFORM:
            raise ValueError(
                f"system scope ({scope.reason}) can only spend from the platform pool, not "
                f"{str(pool)!r}; enter with_scope(workspace_id) to charge a tenant"
            )
        self.scope = scope
        self.pool = pool
        #: ``provider:model``; defaults to ``settings.analysis_llm``.
        self.model = model
        #: Free-form label for metrics and the ledger (``analysis``, ``scoring``, …).
        self.purpose = purpose
        self.clock = clock
        #: Stored with the provider's key: where it is and what its models cost.
        self._options: dict[str, Any] = {}

    @property
    def charged_workspace_id(self) -> str:
        """``usage_ledger.workspace_id`` for every call made through this client."""
        if isinstance(self.scope, SystemScope):
            return PLATFORM_WORKSPACE_ID
        return self.scope.workspace_id

    def _model(self) -> tuple[str, str, str]:
        return (self.model or get_settings().analysis_llm).partition(":")

    def estimate(
        self, messages: list[dict[str, Any]], *, max_tokens: int, tools: list[dict[str, Any]] | None = None
    ) -> float:
        """USD a request may cost at most. Also what one without a reported usage is charged.

        After :meth:`prepare`; before it, a model priced by the owner counts as unknown, which is dear.
        """
        provider, _, model = self._model()
        prompt_bytes = len(json.dumps([messages, tools or []], ensure_ascii=False).encode())
        return get_class(Modality.LLM, provider).price(model or None, self._options).cost(
            Usage(prompt_tokens=int(prompt_bytes / _BYTES_PER_TOKEN), completion_tokens=max_tokens)
        )

    async def prepare(self) -> None:
        """Read what is stored with the key, for a provider that needs it."""
        provider, _, _ = self._model()
        if get_class(Modality.LLM, provider).stored_options:
            async with session_scope() as session:
                stored = await session.execute(
                    select(Credential.settings).where(
                        Credential.provider == key_id(provider, Modality.LLM), Credential.is_active
                    )
                )
                self._options = stored.scalar_one_or_none() or {}

    async def generate(
        self,
        messages: list[dict[str, Any]],
        *,
        max_tokens: int,
        temperature: float = 0.2,
        response_format: dict[str, Any] | None = None,
        tools: list[dict[str, Any]] | None = None,
        request_id: str | None = None,
    ) -> LLMResult:
        """Check budgets, call the model once, record the actual cost.

        ``messages`` are OpenAI-style dicts, so assistant ``tool_calls``, ``tool``
        results and content parts pass through. ``tools`` are function schemas;
        the model's requests come back in :attr:`LLMResult.tool_calls` and are
        never executed here.

        ``request_id`` is the ledger key; pass a stable one to make retries
        idempotent (the ledger upserts absolute values). Raises
        :class:`BudgetExceeded` without calling the provider when the estimate
        does not fit.
        """
        provider, _, model = self._model()
        await self.prepare()
        pricing = get_class(Modality.LLM, provider).price(model or None, self._options)
        estimate = self.estimate(messages, max_tokens=max_tokens, tools=tools)
        request_id = request_id or self.new_request_id()
        before = await self._reserve(request_id, estimate)
        try:
            chain = await self._chain(provider, model or None)
        except Exception:
            await self._settle(request_id, before)
            raise
        try:
            result = await chain.execute(
                lambda adapter, link: _generate(
                    adapter, response_format, [_message(m) for m in messages],
                    temperature=temperature, max_tokens=max_tokens, tools=tools,
                ),
                budget_ms=TIMEOUT_MS,
            )
        except Exception:
            await self._settle(request_id, before)
            raise
        finally:
            await chain.aclose()

        response = result.value
        usage = response.usage
        # A provider that reports no usage is charged the estimate.
        cost = pricing.cost(usage) if usage.prompt_tokens or usage.completion_tokens else estimate
        await self._settle(request_id, cost)
        logger.info("llm %s: %s %s, $%.6f", self.purpose, result.provider, result.model, cost)
        return LLMResult(
            text=response.text,
            model=f"{result.provider}:{result.model or model}",
            request_id=request_id,
            input_tokens=usage.prompt_tokens,
            output_tokens=usage.completion_tokens,
            cost_usd=cost,
            parsed=_parse_json(response.text) if response_format else None,
            tool_calls=tuple(response.tool_calls),
        )

    async def _reserve(self, request_id: str, estimate: float) -> float:
        """Book ``estimate``, or raise. Returns what this request had cost before, if repeated."""
        now = self.clock.now()
        async with session_scope() as session:
            await lock_lines(session)
            stopped = await brakes.stopped(session, now)
            before = 0.0 if stopped else await self._book(session, request_id, estimate, now)
        if stopped:  # raised after the commit: the breaker may have tripped just now
            raise BudgetExceeded("DIALING_PAUSED", f"{self.purpose}: all spending is paused")
        return before

    async def _book(self, session: AsyncSession, request_id: str, estimate: float, now: datetime) -> float:
        workspace_id, pool = self.charged_workspace_id, UsagePool(self.pool)
        left = await pools.remaining(
            session, workspace_id=workspace_id, pool=pool, at=now, leave_out=request_id
        )
        if estimate > left.pool_usd:
            raise BudgetExceeded(
                "GLOBAL_POOL_EXHAUSTED", f"{self.purpose}: the {pool} pool has no room for ${estimate:.4f}"
            )
        if estimate > left.usd:
            raise BudgetExceeded("USER_CAP_USD", f"{self.purpose}: ${max(left.usd, 0):.4f} is left for today")
        before = (
            await session.execute(
                select(UsageLedger.amount).where(
                    UsageLedger.workspace_id == workspace_id,
                    UsageLedger.source_kind == UsageSourceKind.LLM,
                    UsageLedger.source_id == request_id,
                    UsageLedger.category == UsageCategory.USD,
                )
            )
        ).scalar_one_or_none()
        await self._record(session, request_id, estimate)
        await brakes.warn_lifetime(session, now)
        return float(before or 0)

    async def _settle(self, request_id: str, amount: float) -> None:
        async with session_scope() as session:
            await self._record(session, request_id, amount)

    async def _record(self, session: AsyncSession, request_id: str, amount: float) -> None:
        await upsert_usage(
            session,
            workspace_id=self.charged_workspace_id,
            at=self.clock.now(),
            source_kind=UsageSourceKind.LLM,
            source_id=request_id,
            category=UsageCategory.USD,
            pool=self.pool,
            amount=round(amount, 6),
        )

    async def _chain(self, provider: str, model: str | None) -> ProviderChainRuntime[Any]:
        """One provider, with the vault's key or else the environment's."""
        key = key_id(provider, Modality.LLM)
        async with session_scope() as session:
            ciphertext = (
                await session.execute(
                    select(Credential.ciphertext).where(
                        Credential.provider == key, Credential.is_active
                    )
                )
            ).scalar_one_or_none()
        vault = DictCredentialResolver({key: decrypt(ciphertext)} if ciphertext else {}, {key: self._options})
        return build_llm_chain(
            ProviderChain(links=[ProviderLink(provider=provider, model=model, timeout_ms=TIMEOUT_MS)]),
            ChainedCredentialResolver(vault, EnvCredentialResolver()),
        )

    @staticmethod
    def new_request_id() -> str:
        return str(uuid.uuid4())
