"""``opt_out``: the caller wants no more calls (ARCHITECTURE §6.3).

Takes no arguments on purpose, like ``confirm_action``: whether the caller
confirmed is read from the transcript, not claimed by the model. The worker
provides the handler for each call, so this builtin is not in
``BUILTIN_HANDLERS``. The control plane adds it to the plan of every phone call,
whatever the agent's own tools are.
"""

from __future__ import annotations

from core.config.schemas import ToolConfig

NAME = "opt_out"

CONFIG = ToolConfig(
    name=NAME,
    description=(
        "Call this whenever the caller asks not to be called again, to stop calling, or to be taken off the "
        "list. It tells you the question to ask. Call it again after they have answered that question."
    ),
    filler_phrase=None,
)
