"""Running what the background loops would (tests start none of them)."""

from __future__ import annotations

from control_plane.scheduler.loop import dial_runner


async def run_dials() -> int:
    """Dial every queued call, of any test, on the registered fake backend."""
    return await dial_runner().drain()
