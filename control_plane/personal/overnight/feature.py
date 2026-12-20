"""P4 in the background: what it runs and emits."""

from __future__ import annotations

from control_plane.events.types import EventType
from control_plane.jobs.features import Feature
from control_plane.personal.overnight.runner import run_list, send_report
from control_plane.personal.overnight.service import REPORT_JOB, RUN_JOB

FEATURE = Feature(
    "P4",
    jobs={REPORT_JOB: send_report},
    slow_jobs={RUN_JOB: run_list},
    emits=frozenset({EventType.DEFERRED_REPORT_READY}),
)
