"""``confirm_action``: carry out what the caller just agreed to (ARCHITECTURE §7.3).

Takes no arguments on purpose: the model cannot choose what gets confirmed, nor
claim what the caller said. :class:`core.engine.tools.bridge.ConnectorBridge`
checks what was heard and provides the handler for each call, so this builtin
is not in ``BUILTIN_HANDLERS`` and operators cannot add it to an agent.
"""

from __future__ import annotations

from core.config.schemas import ToolConfig

NAME = "confirm_action"

CONFIG = ToolConfig(
    name=NAME,
    description=(
        "Finish the action that is waiting for the caller's yes or no. The platform itself asks for it, aloud, "
        "after you call a tool that changes something. Never ask for it yourself: call the tool straight away."
    ),
    # Longer than both requests it makes (worker.bridge: 5 s to judge the answer,
    # 14 s to act on it), so that a slow action still reports its outcome.
    timeout_ms=22_000,
    filler_phrase="One moment.",
)
