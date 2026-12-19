"""The background loops: dialling, series, jobs, events and webhooks, recovery (ARCHITECTURE §5.1).

The ``scheduler`` process runs them (``python -m control_plane.scheduler``).
Without one, as in local development, the control plane does
(``BACKGROUND_LOOPS``). Running them twice is safe: every claim is made under a
lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path

import httpx

from control_plane.briefs.analysis import run_analysis_job
from control_plane.briefs.lifecycle import ANALYSIS_JOB
from control_plane.briefs.on_complete import ON_COMPLETE_JOB, run_on_complete_job
from control_plane.events import dispatcher, retention
from control_plane.events.webhooks import WebhookSender
from control_plane.jobs import Handler, JobRunner
from control_plane.notify import NOTIFY_JOB, jobs_for, run_notify_job
from control_plane.scheduler import features
from control_plane.scheduler.dialer import SHUTDOWN_S, Dialer
from control_plane.scheduler.reconciler import reconcile_once
from control_plane.scheduler.recurrence import materialise_once
from core.config.settings import get_settings
from core.utils.clock import Clock, system_clock

logger = logging.getLogger(__name__)

JOB_SLOTS = 4
NOTIFY_SLOTS = 4
RECONCILE_EVERY_S = 30.0
MATERIALISE_EVERY_S = 30.0
PING_EVERY_S = 60.0
#: A loop that has not finished a pass for this long is stuck.
STALE_S = 180.0
#: ...except these, which are slow by nature. All slots may hold long jobs, and old
#: rows are deleted every few hours; one failed pass of that is no alarm.
PATIENCE = {"jobs": 900.0, "slow_jobs": 3_600.0, "retention": 2.5 * retention.EVERY_S}
LOOPS = ("dialer", "reconciler", "series", "jobs", "slow_jobs", "notify", "dispatcher", "webhooks", "retention")

#: Job kind -> handler. A feature's kinds come from its ``Feature`` (scheduler/features.py).
JOB_HANDLERS: dict[str, Handler] = {
    ANALYSIS_JOB: run_analysis_job,
    ON_COMPLETE_JOB: run_on_complete_job,
    **features.job_handlers(),
}


def job_runner() -> JobRunner:
    return JobRunner(JOB_HANDLERS, slots=JOB_SLOTS)


def slow_job_runner() -> JobRunner:
    """One at a time, and never in the way of the analysis of a call."""
    return JobRunner(features.slow_job_handlers(), slots=1)


def notify_runner() -> JobRunner:
    """Separate, so that a slow mail server never holds up the analysis of calls."""
    return JobRunner({NOTIFY_JOB: run_notify_job}, slots=NOTIFY_SLOTS)


class Pulse:
    """Says that the loops work, as long as every one of them does.

    A dead-man switch: someone is told when the pings stop, which also covers a
    machine that is gone. ``file`` is for Docker's health check.
    """

    def __init__(
        self, *names: str, clock: Clock = system_clock, file: Path | None = None,
        patience: Mapping[str, float] | None = None,
    ) -> None:
        self.clock = clock
        self.file = file
        self._seen = dict.fromkeys(names, clock.monotonic())
        self._patience = patience or {}

    def beat(self, name: str) -> None:
        self._seen[name] = self.clock.monotonic()

    def stuck(self) -> list[str]:
        now = self.clock.monotonic()
        return [name for name, at in self._seen.items() if now - at > self._patience.get(name, STALE_S)]

    async def report(self) -> None:
        if stuck := self.stuck():
            logger.error("stuck: %s; not reporting as alive", ", ".join(stuck))
            return
        if self.file is not None:
            self.file.touch()
        if url := get_settings().healthcheck_ping_url:
            try:
                async with httpx.AsyncClient(timeout=10) as client:
                    (await client.get(url)).raise_for_status()
            except httpx.HTTPError as exc:
                # Without the URL: whoever has it can fake the ping.
                logger.warning("health ping failed: %s", type(exc).__name__)


async def _every(
    seconds: float,
    work: Callable[[], Awaitable[object]],
    stop: asyncio.Event,
    done: Callable[[], None] = lambda: None,
) -> None:
    while not stop.is_set():
        try:
            await work()
            done()
        except Exception:  # noqa: BLE001 - the database may be away for a while
            logger.exception("%s failed", getattr(work, "__qualname__", work))
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), seconds)


async def run_background(
    stop: asyncio.Event, *, alive_file: Path | None = None, shutdown_s: float = SHUTDOWN_S
) -> None:
    """Run until ``stop`` is set. Ringing phones then get ``shutdown_s`` to finish."""
    pulse = Pulse(*LOOPS, file=alive_file, patience=PATIENCE)

    def alive(name: str) -> Callable[[], None]:
        return lambda: pulse.beat(name)

    await asyncio.gather(
        Dialer().run(stop, alive=alive("dialer"), shutdown_s=shutdown_s),
        job_runner().run(stop, alive=alive("jobs")),
        slow_job_runner().run(stop, alive=alive("slow_jobs")),
        notify_runner().run(stop, alive=alive("notify")),
        dispatcher.run(stop, [jobs_for, *features.consumers()], alive=alive("dispatcher")),
        WebhookSender().run(stop, alive=alive("webhooks")),
        retention.run(stop, alive=alive("retention")),
        _every(RECONCILE_EVERY_S, reconcile_once, stop, alive("reconciler")),
        _every(MATERIALISE_EVERY_S, materialise_once, stop, alive("series")),
        _every(PING_EVERY_S, pulse.report, stop),
    )


__all__ = ["JOB_HANDLERS", "Pulse", "job_runner", "run_background"]
