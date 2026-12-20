"""Builtin tools: one module per tool, each exporting ``HANDLER`` and ``CONFIG``.

Registered here (and only here) by name. ``confirm``, ``pin``, ``opt_out``,
``allow_calls`` and ``snooze`` need a handler per call, which the worker registers.
"""

from __future__ import annotations

from core.config.schemas import ToolConfig
from core.engine.tools.builtins import end_call, time, transfer
from core.engine.tools.context import ToolHandler

BUILTIN_HANDLERS: dict[str, ToolHandler] = {
    "end_call": end_call.HANDLER,
    "transfer_call": transfer.HANDLER,
    "get_current_time": time.HANDLER,
}

#: Ready-made configs an operator can enable from the dashboard with one click.
BUILTIN_TOOL_CONFIGS: dict[str, ToolConfig] = {
    "end_call": end_call.CONFIG,
    "transfer_call": transfer.CONFIG,
    "get_current_time": time.CONFIG,
}
