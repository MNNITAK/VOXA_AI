"""``snooze`` and ``reminder_done``: the end of a reminder or wake-up call (ARCHITECTURE §11.1 P5).

Offered only in such calls. Neither dials or decides: the control plane makes the
next call, which the scheduler places, and limits how often. The worker provides
the handlers, so these builtins are not in ``BUILTIN_HANDLERS`` and operators
cannot add them to an agent.
"""

from __future__ import annotations

from core.config.schemas import ToolConfig

NAME = "snooze"
DONE = "reminder_done"
MAX_MINUTES = 60

CONFIG = ToolConfig(
    name=NAME,
    description=(
        "Call the person again in a few minutes. Use it at once when they ask for more time or to be called "
        "later; do not ask them to confirm. It answers with the time of the next call, or says why there is none."
    ),
    parameters=[
        {
            "name": "minutes",
            "type": "integer",
            "description": f"How many minutes they said, 1 to {MAX_MINUTES}. Omit it if they did not say.",
            "required": False,
        }
    ],  # type: ignore[list-item]
    filler_phrase=None,
)

DONE_CONFIG = ToolConfig(
    name=DONE,
    description=(
        "Note that the person has done, or has taken note of, what this call reminds them of, or that they are up. "
        "It also takes back a snooze asked for in this call."
    ),
    filler_phrase=None,
)
