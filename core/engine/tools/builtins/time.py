"""``get_current_time``. Owned by W0-4 (workspace/recipient timezone, B9)."""

from __future__ import annotations

import logging
from typing import Any

from core.config.schemas import ToolConfig
from core.engine.tools.context import ToolExecutionContext

logger = logging.getLogger("core.engine.tools")


async def _get_current_time(arguments: dict[str, Any], ctx: ToolExecutionContext) -> str:
    """Models have no clock; without this they confidently invent dates."""
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    return f"Current UTC time is {now.strftime('%A, %d %B %Y at %H:%M')} UTC."


HANDLER = _get_current_time

CONFIG = ToolConfig(
    name="get_current_time",
    description="Get the current date and time. Use before discussing scheduling.",
    kind="builtin",
    parameters=[],
    filler_phrase=None,
)
