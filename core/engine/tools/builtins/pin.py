"""``request_pin``: ask for the caller's PIN on the keypad (ARCHITECTURE §7.3).

Takes no arguments, so there is nowhere for digits to go. They travel from the
phone's keypad to the control plane without passing the model or the
transcript; see :class:`core.engine.tools.bridge.PinCollector`.
"""

from __future__ import annotations

from core.config.schemas import ToolConfig

NAME = "request_pin"

CONFIG = ToolConfig(
    name=NAME,
    description=(
        "Ask the caller to enter their PIN on the phone keypad. Use it only when an action needs the "
        "caller to be verified. Never ask for the PIN to be spoken."
    ),
    timeout_ms=5_000,
    filler_phrase=None,
)
