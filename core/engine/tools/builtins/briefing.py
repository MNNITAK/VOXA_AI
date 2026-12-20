"""``daily_briefing``: what a morning or evening call has to tell (ARCHITECTURE §11.1 P6).

Offered only in such calls. The control plane judges the person's own words first:
the model neither decides who is on the phone nor can claim what they said. The
worker provides the handler, so this is not in ``BUILTIN_HANDLERS``.
"""

from __future__ import annotations

from core.config.schemas import ToolConfig

NAME = "daily_briefing"

CONFIG = ToolConfig(
    name=NAME,
    description=(
        "Get what there is to tell them. Call it right after they answered whether it is them, whatever the "
        "answer was: it checks their answer, and gives nothing to anybody else."
    ),
    #: The calendar may take a while (``connectors.executor.RUN_TIMEOUT_S``).
    timeout_ms=18_000,
    filler_phrase=None,
)
