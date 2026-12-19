"""``get_current_time`` answers in the zone of the call, not in UTC."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from core.engine.tools import BUILTIN_HANDLERS, ToolExecutionContext
from core.utils.clock import FakeClock

# 20:00 UTC on Friday is already Saturday in India.
LATE_FRIDAY = datetime(2026, 1, 2, 20, 0, tzinfo=timezone.utc)


async def _ask(metadata: dict) -> str:
    ctx = ToolExecutionContext(call_id="c", metadata=metadata, clock=FakeClock(LATE_FRIDAY))
    return await BUILTIN_HANDLERS["get_current_time"]({}, ctx)


@pytest.mark.parametrize(
    ("zone", "expected"),
    [
        ("Asia/Kolkata", "Saturday, 03 January 2026 at 01:30 (Asia/Kolkata, UTC+05:30)"),
        ("America/New_York", "Friday, 02 January 2026 at 15:00 (America/New_York, UTC-05:00)"),
    ],
)
async def test_uses_the_call_time_zone(zone, expected):
    assert expected in await _ask({"timezone": zone})


@pytest.mark.parametrize("metadata", [{}, {"timezone": None}, {"timezone": "Mars/Base"}, {"timezone": "../x"}])
async def test_missing_or_bad_zone_uses_the_default_zone(metadata):
    assert "01:30 (Asia/Kolkata" in await _ask(metadata)
