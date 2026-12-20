"""``snooze`` and ``reminder_done`` for one reminder or wake-up call (ARCHITECTURE §11.1 P5)."""

from __future__ import annotations

import logging
from typing import Any

from core.briefs.contract import PERSONAL_KINDS
from core.briefs.plan import CallPlan
from core.engine.tools.builtins import snooze
from core.engine.tools.context import ToolHandler
from worker.bridge import ControlPlaneClient, ControlPlaneError

logger = logging.getLogger(__name__)


def handlers(client: ControlPlaneClient, plan: CallPlan, call_token: str) -> dict[str, ToolHandler]:
    """By tool name. None for a call that is not about a reminder."""
    if plan.kind not in PERSONAL_KINDS:
        return {}

    async def ask(path: str, body: dict[str, Any], failed: str) -> str:
        try:
            return (await client.post_private(f"/calls/{plan.call_id}/{path}", call_token, body))["content"]
        except ControlPlaneError as exc:
            logger.error("call %s: %s failed: %s", plan.call_id, path, exc)
            return failed

    async def later(arguments: dict[str, Any], context: Any) -> str:  # noqa: ARG001
        minutes = arguments.get("minutes")
        return await ask(
            "snooze",
            {"minutes": minutes} if type(minutes) is int else {},
            # Somebody who believes in a call that never comes oversleeps.
            "Error: no further call could be set. Say so clearly, and ask them to set an alarm themselves.",
        )

    async def done(arguments: dict[str, Any], context: Any) -> str:  # noqa: ARG001
        return await ask("reminder-done", {}, "It could not be noted. Say goodbye.")

    return {snooze.NAME: later, snooze.DONE: done}
