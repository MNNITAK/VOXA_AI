"""Simulated telephony for tests and development (F9). See ``docs/SIM_HARNESS.md``.

Never imported by the API, the scheduler or the worker. ``FakeTelephony`` also
refuses to construct or dial when ``ENVIRONMENT`` is production.
"""

from control_plane.sim.headless import HeadlessResult, run_headless_call, sim_worker
from control_plane.sim.journal import (
    CRASH_POINTS,
    CrashingJournal,
    JournalViolation,
    MemoryJournal,
    SimulatedCrash,
)
from control_plane.sim.telephony import (
    Dial,
    DialAborted,
    FakeRoom,
    FakeTelephony,
    FakeTelephonyForbidden,
    Outcome,
    fake_telephony,
)

__all__ = [
    "CRASH_POINTS",
    "CrashingJournal",
    "Dial",
    "DialAborted",
    "FakeRoom",
    "FakeTelephony",
    "FakeTelephonyForbidden",
    "HeadlessResult",
    "JournalViolation",
    "MemoryJournal",
    "Outcome",
    "SimulatedCrash",
    "fake_telephony",
    "run_headless_call",
    "sim_worker",
]
