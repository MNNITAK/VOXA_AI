"""Claims jobs and runs their handlers, each in its own workspace's scope."""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import os
import secrets
from collections.abc import Awaitable, Callable, Mapping

from control_plane.jobs import queue
from control_plane.jobs.queue import ClaimedJob
from control_plane.tenancy.scope import system_scope, with_scope
from core.utils.clock import Clock, system_clock

logger = logging.getLogger(__name__)

#: Runs in ``with_scope(job.workspace_id)``, or a system scope for a platform
#: job. Returning completes the job; raising retries it.
Handler = Callable[[ClaimedJob], Awaitable[None]]

POLL_S = 1.0
HEARTBEAT_S = 20.0
#: How long a stopping process lets running jobs finish. Inside the 10 s Docker
#: waits before killing it.
SHUTDOWN_S = 8.0


class JobRunner:
    """Runs jobs of the given kinds, at most ``slots`` at a time.

    Run several in several processes: the claim keeps them apart. Use separate
    runners for kinds that must not hold each other up.
    """

    def __init__(self, handlers: Mapping[str, Handler], *, slots: int, clock: Clock = system_clock) -> None:
        self.handlers = dict(handlers)
        self.slots = slots
        self.clock = clock
        self.owner = f"{os.getpid()}-{secrets.token_hex(6)}"
        self._running: set[asyncio.Task[None]] = set()
        #: The number of each workspace's last turn.
        self._served: dict[str, int] = {}
        self._turn = itertools.count(1)

    async def run(self, stop: asyncio.Event, *, alive: Callable[[], None] = lambda: None) -> None:
        """Claim and run until ``stop`` is set, then let running jobs finish.

        ``alive`` is called after every pass, unless all slots hold the same jobs
        as before.
        """
        before: set[asyncio.Task[None]] = set()
        while not stop.is_set():
            claimed = 0
            try:
                claimed = await self._start_due()
                if len(self._running) < self.slots or self._running != before:
                    alive()
                before = set(self._running)
            except Exception:  # noqa: BLE001 - the database may be away for a while
                logger.exception("could not claim jobs")
            if claimed and len(self._running) < self.slots:
                continue
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(stop.wait(), POLL_S)
        if self._running:
            _, late = await asyncio.wait(self._running, timeout=SHUTDOWN_S)
            for task in late:
                task.cancel()
            await asyncio.gather(*late, return_exceptions=True)

    async def drain(self) -> int:
        """Run everything due now and wait for it. For tests and scripts."""
        total = 0
        while claimed := await self._start_due():
            total += claimed
            await asyncio.gather(*self._running)
        return total

    async def _start_due(self) -> int:
        free = self.slots - len(self._running)
        if free <= 0 or not self.handlers:
            return 0
        jobs = await queue.claim(
            self.owner, kinds=list(self.handlers), limit=free, now=self.clock.now(), served=self._served,
            # One place stays free for the others.
            per_workspace=max(1, self.slots - 1),
        )
        for job in jobs:
            self._served[job.workspace_id or queue.PLATFORM] = next(self._turn)
            task = asyncio.create_task(self._run(job), name=f"job-{job.kind}-{job.id}")
            self._running.add(task)
            task.add_done_callback(self._running.discard)
        return len(jobs)

    async def _run(self, job: ClaimedJob) -> None:
        beat = asyncio.create_task(self._keep_lease(job))
        scope = with_scope(job.workspace_id) if job.workspace_id else system_scope(f"job.{job.kind}")
        try:
            with scope:
                await self.handlers[job.kind](job)
        except Exception as exc:  # noqa: BLE001
            logger.exception("job %s (%s) failed, attempt %d", job.id, job.kind, job.attempt)
            with contextlib.suppress(Exception):  # the lease runs out and it is claimed again
                await queue.fail(job, f"{type(exc).__name__}: {exc}", now=self.clock.now())
        else:
            try:
                await queue.complete(job, now=self.clock.now())
            except Exception:  # noqa: BLE001
                logger.exception("job %s (%s) ran but was not marked done", job.id, job.kind)
        finally:
            beat.cancel()
            await asyncio.gather(beat, return_exceptions=True)

    async def _keep_lease(self, job: ClaimedJob) -> None:
        while True:
            await asyncio.sleep(HEARTBEAT_S)
            try:
                if not await queue.heartbeat(job, now=self.clock.now()):
                    logger.warning("job %s (%s): the lease was lost", job.id, job.kind)
                    return
            except Exception as exc:  # noqa: BLE001
                logger.warning("job %s (%s): could not renew the lease: %s", job.id, job.kind, exc)
