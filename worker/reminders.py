"""The builtins of a call to oneself: ``snooze``, ``reminder_done``, ``daily_briefing`` (ARCHITECTURE §11.1 P5, P6)."""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from typing import Any

from core.briefs.contract import PERSONAL_KINDS
from core.briefs.plan import CallPlan
from core.config.enums import Speaker
from core.engine.context import TranscriptEntry
from core.engine.tools.builtins import briefing, snooze
from core.engine.tools.context import ToolHandler
from worker.bridge import QUICK_TIMEOUT_S, ControlPlaneClient, ControlPlaneError

logger = logging.getLogger(__name__)


def last_reply(transcript: Iterable[TranscriptEntry]) -> str:
    """What the person said since the agent last spoke. Empty if the agent has not spoken."""
    said: list[str] | None = None
    for entry in transcript:
        if entry.speaker == Speaker.AGENT:
            said = []
        elif entry.speaker == Speaker.USER and said is not None:
            said.append(entry.text)
    return " ".join(said or ())


def last_lines(transcript: Iterable[TranscriptEntry]) -> list[str]:
    """What they said last, oldest first. Enough for "later" and then "ten minutes"."""
    return [e.text[-1_000:] for e in transcript if e.speaker == Speaker.USER][-2:]


def handlers(
    client: ControlPlaneClient, plan: CallPlan, call_token: str,
    transcript: Callable[[], Iterable[TranscriptEntry]] = tuple,
) -> dict[str, ToolHandler]:
    """By tool name. None for a call that is not about a reminder."""
    if plan.kind not in PERSONAL_KINDS:
        return {}

    async def ask(path: str, body: dict[str, Any], failed: str, *, timeout_s: float = QUICK_TIMEOUT_S) -> str:
        url = f"/calls/{plan.call_id}/{path}"
        try:
            return (await client.post_private(url, call_token, body, timeout_s=timeout_s))["content"]
        except ControlPlaneError as exc:
            logger.error("call %s: %s failed: %s", plan.call_id, path, exc)
            return failed

    async def later(arguments: dict[str, Any], context: Any) -> str:  # noqa: ARG001
        minutes = arguments.get("minutes")
        return await ask(
            "snooze",
            {**({"minutes": minutes} if type(minutes) is int else {}), "heard": last_lines(transcript())},
            # Somebody who believes in a call that never comes oversleeps.
            "Error: no further call could be set. Say so clearly, and ask them to set an alarm themselves.",
        )

    async def done(arguments: dict[str, Any], context: Any) -> str:  # noqa: ARG001
        return await ask("reminder-done", {}, "It could not be noted. Say goodbye.")

    async def tell(arguments: dict[str, Any], context: Any) -> str:  # noqa: ARG001
        return await ask(
            "daily-briefing",
            {"reply": last_reply(transcript())[:2_000]},
            "Error: it could not be loaded. Apologise, say that it is on the dashboard, and say goodbye.",
            timeout_s=briefing.CONFIG.timeout_ms / 1000 - 1,
        )

    return {snooze.NAME: later, snooze.DONE: done, briefing.NAME: tell}
