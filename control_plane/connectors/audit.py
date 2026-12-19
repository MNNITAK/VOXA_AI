"""``tool_audit``: the one writer, and what it leaves out (ARCHITECTURE §7.3 step 7)."""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import ToolAudit

#: Fields whose value is never kept, whatever it looks like.
_SECRET_FIELD = re.compile(
    r"(?:^|[_-])(?:pin|otp|cvv)(?:$|[_-])|passw|passcode|secret|token|api_?key|credential|authorization",
    re.I,
)
_SECRET_TEXT = (
    re.compile(r"\b(pin|otp|cvv|password|passcode)\b(\D{0,12})\d[\d -]{2,}", re.I),
    re.compile(r"\b(?:\d[ -]?){13,19}\b"),  # card numbers
)
MAX_TEXT = 500


def redact(value: Any, field: str = "", depth: int = 0) -> Any:
    """A copy fit to keep: secrets masked, long text cut."""
    if field and _SECRET_FIELD.search(field):
        return "[removed]"
    if depth > 5:
        return "[nested]"
    if isinstance(value, dict):
        return {str(k)[:64]: redact(v, str(k), depth + 1) for k, v in list(value.items())[:50]}
    if isinstance(value, (list, tuple)):
        return [redact(v, "", depth + 1) for v in value[:50]]
    if isinstance(value, str):
        text = value.replace("\x00", "")
        text = _SECRET_TEXT[0].sub(r"\1\2[removed]", text)
        text = _SECRET_TEXT[1].sub("[removed]", text)
        return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + "…"
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return str(type(value).__name__)


def record(
    session: AsyncSession,
    *,
    workspace_id: str,
    connector_id: str,
    tool_name: str,
    tier: str,
    decision: str,
    reason: str | None = None,
    user_id: str | None = None,
    call_id: str | None = None,
    run_id: str | None = None,
    principal: str | None = None,
    args: dict[str, Any] | None = None,
    result_summary: str | None = None,
    latency_ms: int | None = None,
) -> None:
    """Add one row to the caller's transaction.

    ``reason`` and ``result_summary`` must be our own words, never a provider's.
    """
    session.add(
        ToolAudit(
            workspace_id=workspace_id,
            connector_id=connector_id[:48],
            tool_name=tool_name.replace("\x00", "")[:64],
            tier=tier,
            decision=decision,
            reason=reason,
            user_id=user_id,
            call_id=call_id,
            run_id=run_id,
            principal=str(principal) if principal else None,
            args_redacted=redact(args or {}),
            result_summary=result_summary,
            latency_ms=latency_ms,
        )
    )
