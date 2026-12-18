"""``end_call``: hang up after the closing line."""

from __future__ import annotations

import logging
from typing import Any

from core.config.schemas import ToolConfig
from core.engine.tools.context import ToolExecutionContext

logger = logging.getLogger("core.engine.tools")


async def _end_call(arguments: dict[str, Any], ctx: ToolExecutionContext) -> str:
    """Hang up once the agent has finished its closing line."""
    reason = arguments.get("reason", "conversation complete")
    logger.info("call %s: agent ending call (%s)", ctx.call_id, reason)
    # Deliberately does not hang up here - the engine speaks the farewell
    # first, then closes. Hanging up now would clip the last sentence.
    return "The call will end after your closing message."


HANDLER = _end_call

CONFIG = ToolConfig(
    name="end_call",
    description=(
        "End the phone call. Use only when the conversation is genuinely "
        "finished or the caller asks to hang up."
    ),
    kind="builtin",
    parameters=[
        {
            "name": "reason",
            "type": "string",
            "description": "Short reason the call is ending.",
            "required": False,
        }
    ],  # type: ignore[list-item]
    filler_phrase=None,
)
