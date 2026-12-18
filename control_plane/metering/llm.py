"""``MeteredLLM``: the one way the control plane calls an LLM (ARCHITECTURE A11, §6.7). Interface frozen in W0-1.

Every control-plane LLM call - post-call analysis, lead scoring, builder
drafts, fact sheets, the deferred planner, the timeparse fallback, ingest
summaries, sims and LLM personas - goes through
``MeteredLLM(scope, pool).generate(...)``. Before the call it checks the
workspace caps and the global pool using a conservative estimate from
``max_tokens``; after it, it upserts the actual cost into ``usage_ledger``
(``source_kind='llm'``, ``source_id=request_id``). Using provider chains
directly outside ``metering/`` and the worker is banned (import-linter).

The implementation lands with the first consumer (W0-3's ``call.analyze`` job).
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from control_plane.tenancy.scope import Scope, SystemScope
from core.config.enums import UsagePool


class BudgetExceeded(Exception):
    """Refused before calling the provider: a workspace cap or global pool is exhausted."""

    def __init__(self, reason_code: str, detail: str = "") -> None:
        super().__init__(f"{reason_code}: {detail}" if detail else reason_code)
        #: A :class:`~control_plane.compliance.gate.ReasonCode` value, e.g.
        #: ``GLOBAL_POOL_EXHAUSTED`` or ``USER_CAP_USD``.
        self.reason_code = reason_code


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
    raw: dict[str, Any] = field(default_factory=dict, compare=False)


class MeteredLLM:
    """A budget-checked, ledger-writing LLM client bound to one scope and pool.

    ``pool`` is the budget the spend draws from: ``self`` for personal
    features, ``sandbox`` / ``approved`` by workspace trust, ``platform`` for
    verification and admin work (§6.7).
    """

    def __init__(
        self,
        scope: Scope | SystemScope,
        pool: UsagePool,
        *,
        model: str | None = None,
        purpose: str = "generic",
    ) -> None:
        self.scope = scope
        self.pool = pool
        #: ``provider:model``; defaults to ``settings.analysis_llm``.
        self.model = model
        #: Free-form label for metrics and the ledger (``analysis``, ``scoring``, …).
        self.purpose = purpose

    async def generate(
        self,
        messages: list[dict[str, str]],
        *,
        max_tokens: int,
        temperature: float = 0.2,
        response_format: dict[str, Any] | None = None,
        request_id: str | None = None,
    ) -> LLMResult:
        """Check budgets, call the model once, record the actual cost.

        ``request_id`` is the ledger key; pass a stable one to make retries
        idempotent (the ledger upserts absolute values). Raises
        :class:`BudgetExceeded` without calling the provider when the estimate
        does not fit.
        """
        raise NotImplementedError("MeteredLLM.generate is implemented with W0-3's analysis job")

    @staticmethod
    def new_request_id() -> str:
        return str(uuid.uuid4())
