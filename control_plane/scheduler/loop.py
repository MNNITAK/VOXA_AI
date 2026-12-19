"""The background loops: dialling, other jobs, and recovery.

TEMPORARY(F2): started by the control plane's lifespan (``main.py``). F2 starts
the same coroutine from the scheduler process. Running it twice is safe: every
claim skips locked rows.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging

from control_plane.briefs.analysis import run_analysis_job
from control_plane.briefs.lifecycle import ANALYSIS_JOB
from control_plane.jobs import JobRunner
from control_plane.scheduler.dialer import DIAL_JOB, run_dial_job
from control_plane.scheduler.reconciler import reconcile_once

logger = logging.getLogger(__name__)

#: Phones ringing at once, per process. A dial holds its slot until it is
#: answered or over.
DIAL_SLOTS = 10
JOB_SLOTS = 4
RECONCILE_EVERY_S = 30.0


def dial_runner() -> JobRunner:
    """Separate from the other jobs, so neither holds the other up."""
    return JobRunner({DIAL_JOB: run_dial_job}, slots=DIAL_SLOTS)


def job_runner() -> JobRunner:
    return JobRunner({ANALYSIS_JOB: run_analysis_job}, slots=JOB_SLOTS)


async def _reconcile(stop: asyncio.Event) -> None:
    while not stop.is_set():
        try:
            await reconcile_once()
        except Exception:  # noqa: BLE001 - the database may be away for a while
            logger.exception("reconciler failed")
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(stop.wait(), RECONCILE_EVERY_S)


async def run_background(stop: asyncio.Event) -> None:
    """Run until ``stop`` is set."""
    await asyncio.gather(dial_runner().run(stop), job_runner().run(stop), _reconcile(stop))
