"""Builtin tools: one module per tool, each exporting ``HANDLER`` and ``CONFIG``.

Registered here (and only here) by name. Modules for builtins planned by
later workstreams (``opt_out``, ``confirm``, ``pin``, ``snooze``) are added
by their owners; an unregistered module is never offered to the model.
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
