"""What one quality check may ask the model, and spend on it.

Imports the simulator, so only the job does (``builder.simulate``).
"""

from __future__ import annotations

import asyncio
import logging
from concurrent.futures import Future
from typing import Any, Literal, NoReturn

from sqlalchemy import select, update

from control_plane.builder.usage import CutOff, ask
from control_plane.db.models import SimRun
from control_plane.db.session import session_scope
from control_plane.metering import llm
from control_plane.tenancy.scope import require_tenant_scope, with_scope
from core.config.enums import SimRunStatus, UsagePool
from core.config.settings import get_settings
from core.sim.vtime import real_io
from core.utils.clock import system_clock

logger = logging.getLogger(__name__)

#: Below the 30 s after which a frozen virtual clock gives up (``vtime.STALL_GUARD_S``).
ANSWER_S = 20.0

Stop = Literal["cancelled", "run_budget", "daily_budget", "paused", "interrupted"]


class Stopped(Exception):
    """This check may not ask the model again; :attr:`RunBudget.stopped` says why."""


class RunBudget:
    """One quality check's model: asks, adds up the cost, and knows when to stop.

    The spend is on the run's row after every answer, so it also counts after a
    restart, and a cancelled check stops within one answer. Simulated calls run on
    a loop of their own; the database and the provider stay on this one.
    """

    def __init__(self, run_id: str, *, pool: UsagePool) -> None:
        self.run_id = run_id
        self.pool = pool
        self.limit_usd = get_settings().sim_run_usd
        self.stopped: Stop | None = None
        #: Since it was last set to 0: one simulated call's share.
        self.call_usd = 0.0
        self._dearest = 0.0
        self._workspace_id = require_tenant_scope().workspace_id
        self._loop = asyncio.get_running_loop()
        self._pending: set[Future[llm.LLMResult]] = set()

    async def ask(self, messages: list[dict[str, Any]], **options: Any) -> llm.LLMResult:
        """From the loop of a simulated call, or from our own."""
        if asyncio.get_running_loop() is self._loop:
            return await self._ask(messages, options)
        if self.stopped:
            raise Stopped(self.stopped)
        future = asyncio.run_coroutine_threadsafe(self._ask(messages, options), self._loop)
        self._pending.add(future)
        try:
            with real_io():
                return await asyncio.wrap_future(future)
        finally:
            self._pending.discard(future)

    def interrupt(self) -> None:
        """This process is stopping: let the simulated call end at once."""
        self.stopped = self.stopped or "interrupted"
        for future in list(self._pending):
            future.cancel()

    async def _ask(self, messages: list[dict[str, Any]], options: dict[str, Any]) -> llm.LLMResult:
        with with_scope(self._workspace_id):
            await self._check()
            client = llm.MeteredLLM(
                require_tenant_scope(), self.pool, model=get_settings().builder_llm, purpose="builder.check"
            )
            try:
                result = await ask(client, messages, timeout_s=ANSWER_S, **options)
            except CutOff as exc:
                await self._spent(exc.cost_usd)
                raise
            except llm.BudgetExceeded as exc:
                logger.info("quality check %s stopped: %s", self.run_id, exc)
                self._stop("paused" if exc.reason_code == "DIALING_PAUSED" else "daily_budget")
            await self._spent(result.cost_usd)
            return result

    async def _spent(self, cost_usd: float) -> None:
        self.call_usd += cost_usd
        self._dearest = max(self._dearest, cost_usd)
        async with session_scope() as session:
            await session.execute(
                update(SimRun)
                .where(SimRun.id == self.run_id)
                .values(cost_usd=SimRun.cost_usd + cost_usd, updated_at=system_clock.now())
            )

    async def _check(self) -> None:
        if self.stopped:
            raise Stopped(self.stopped)
        async with session_scope() as session:
            row = (
                await session.execute(select(SimRun.status, SimRun.cost_usd).where(SimRun.id == self.run_id))
            ).one_or_none()
        if row is None or row.status != SimRunStatus.RUNNING:
            self._stop("cancelled")
        # The next answer may cost as much as the dearest so far.
        if row.cost_usd >= self.limit_usd or row.cost_usd + self._dearest > self.limit_usd:
            self._stop("run_budget")

    def _stop(self, why: Stop) -> NoReturn:
        self.stopped = why
        raise Stopped(why)
