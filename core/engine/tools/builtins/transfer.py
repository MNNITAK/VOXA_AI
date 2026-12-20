"""``transfer_call`` (ARCHITECTURE §6.6).

The model names a destination by label and never sees a number, so nothing a
caller says can send the call elsewhere. The transport asks the control plane,
which resolves the label, decides, and records the decision.
"""

from __future__ import annotations

from typing import Any

from core.config.schemas import ToolConfig
from core.engine.tools.context import ToolExecutionContext

#: ``owner``: the user's own phone. ``front_desk``: the agent's transfer number.
LABELS = ("owner", "front_desk", "helpline")


async def _transfer_call(arguments: dict[str, Any], ctx: ToolExecutionContext) -> str:
    # "Error:" is what tells the engine that the call was not transferred.
    if ctx.call_control is None:
        return "Error: transfers are not available on this call. Offer to take a message instead."
    label = str(arguments.get("destination") or "").strip().lower()
    if label not in LABELS:
        label = "front_desk" if ctx.transfer_number else "owner"
    if not await ctx.call_control.transfer(label):
        return "Error: this call could not be transferred. Apologise and offer to take a message."
    return "The transfer has started. Tell the caller you are connecting them now."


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
            "description": "Who to transfer to. Omit to use the default.",
            "required": False,
            "enum": list(LABELS),
        }
    ],  # type: ignore[list-item]
    # The decision (5 s) and the carrier's answer.
    timeout_ms=20_000,
    filler_phrase="Let me connect you now.",
)
