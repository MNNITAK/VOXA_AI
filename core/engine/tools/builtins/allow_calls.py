"""``allow_calls``: somebody who stopped our calls wants them again (ARCHITECTURE §6.3).

Only the platform's agent for unknown callers has it. Like ``opt_out`` it takes no
arguments: the question and the answer are read from the transcript. The worker
provides the handler for each call.
"""

from __future__ import annotations

from core.config.schemas import ToolConfig

NAME = "allow_calls"

CONFIG = ToolConfig(
    name=NAME,
    description=(
        "Call this when the caller says they stopped calls from Voxa and want to get them again. It tells you the "
        "question to ask. Call it again after they have answered that question."
    ),
    filler_phrase=None,
)
