"""``confirm_action``: carry out what the caller just agreed to (ARCHITECTURE §7.3).

Takes no arguments on purpose: the model cannot choose what gets confirmed, nor
claim what the caller said. :class:`core.engine.tools.bridge.ConnectorBridge`
checks the transcript and provides the handler for each call, so this builtin
is not in ``BUILTIN_HANDLERS`` and operators cannot add it to an agent.
"""

from __future__ import annotations

from core.config.schemas import ToolConfig

NAME = "confirm_action"

CONFIG = ToolConfig(
    name=NAME,
    description=(
        "Finish the action that is waiting for the caller's confirmation. Call this right after the "
        "caller answers the confirmation question, whether they said yes or no."
    ),
    timeout_ms=20_000,
    filler_phrase=None,
)
