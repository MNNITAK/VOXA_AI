"""``get_current_time``, in the time zone of the call.

The zone is ``metadata["timezone"]`` (``CallPlan.timezone``: the recipient's,
else the workspace's), falling back to ``DEFAULT_TIMEZONE``. Answering in UTC
made agents propose slots five and a half hours off in India (B9).
"""

from __future__ import annotations

import logging
from datetime import tzinfo
from typing import Any
from zoneinfo import ZoneInfo

from core.config.schemas import ToolConfig
from core.config.settings import get_settings
from core.engine.tools.context import ToolExecutionContext

logger = logging.getLogger("core.engine.tools")


def _zone(ctx: ToolExecutionContext) -> tuple[str, tzinfo]:
    """The first usable zone for this call, with its name."""
    for name in (ctx.metadata.get("timezone"), get_settings().default_timezone):
        if not name:
            continue
        try:
            return str(name), ZoneInfo(str(name))
        except (ValueError, OSError, LookupError):  # ZoneInfoNotFoundError is a KeyError
            logger.warning("call %s: unknown time zone %r", ctx.call_id, name)
    return "UTC", ZoneInfo("UTC")


async def _get_current_time(arguments: dict[str, Any], ctx: ToolExecutionContext) -> str:
    """Models have no clock; without this they confidently invent dates."""
    name, zone = _zone(ctx)
    now = ctx.clock.now().astimezone(zone)
    offset = now.strftime("%z")
    return (
        f"The current local time is {now.strftime('%A, %d %B %Y at %H:%M')} "
        f"({name}, UTC{offset[:3]}:{offset[3:]})."
    )


HANDLER = _get_current_time

CONFIG = ToolConfig(
    name="get_current_time",
    description="Get the current date and time. Use before discussing scheduling.",
    kind="builtin",
    parameters=[],
    filler_phrase=None,
)
