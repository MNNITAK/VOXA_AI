"""``transfer_call``. Owned by F3: becomes ``transfer_with_approval`` via
``POST /internal/v1/calls/{id}/transfer`` and ``can_transfer`` (§6.6).
"""

from __future__ import annotations

import logging
from typing import Any

from core.config.schemas import ToolConfig
from core.engine.tools.context import ToolExecutionContext

logger = logging.getLogger("core.engine.tools")


async def _transfer_call(arguments: dict[str, Any], ctx: ToolExecutionContext) -> str:
    destination = arguments.get("destination") or ctx.transfer_number
    if not destination:
        return "Error: no transfer destination is configured. Offer to take a message instead."

    if ctx.call_control is None:
        return "Error: transfers are not available on this call."

    ok = await ctx.call_control.transfer(str(destination))
    if not ok:
        return "Error: the transfer failed. Apologise and offer to take a message."
    return f"Transfer to {destination} started. Tell the caller you are connecting them now."


HANDLER = _transfer_call

CONFIG = ToolConfig(
    name="transfer_call",
    description=(
        "Transfer the caller to a human. Use when they explicitly ask for a "
        "person or the request is outside what you can handle."
    ),
    kind="builtin",
    parameters=[
        {
            "name": "destination",
            "type": "string",
            "description": "Phone number to transfer to. Omit to use the default.",
            "required": False,
        }
    ],  # type: ignore[list-item]
    filler_phrase="Let me connect you now.",
)
