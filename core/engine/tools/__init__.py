"""Tool / function calling (package since W0-1; behaviour unchanged).

* :mod:`.context` - ``ToolResult``, ``CallControl``, ``ToolExecutionContext``.
* :mod:`.registry` - ``ToolRegistry``: schema export and dispatch.
* :mod:`.builtins` - one module per builtin tool.
* :mod:`.bridge` - connector tools proxied to the control plane (F4a).
"""

from core.engine.tools.builtins import BUILTIN_HANDLERS, BUILTIN_TOOL_CONFIGS
from core.engine.tools.context import (
    CallControl,
    ConnectorDispatcher,
    ToolExecutionContext,
    ToolHandler,
    ToolResult,
)
from core.engine.tools.registry import ToolRegistry

__all__ = [
    "BUILTIN_HANDLERS",
    "BUILTIN_TOOL_CONFIGS",
    "CallControl",
    "ConnectorDispatcher",
    "ToolExecutionContext",
    "ToolHandler",
    "ToolRegistry",
    "ToolResult",
]
