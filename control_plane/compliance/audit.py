"""Append-only compliance audit writer (ARCHITECTURE §6.2, §3 role split).

The runtime role has INSERT/SELECT only on ``compliance_audit``; this module
is the one writer. It never updates or deletes.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import ComplianceAudit

#: Bumped whenever the set or order of checks changes; stored on every audit row.
GATE_VERSION = "f3-2"


async def record_decision(
    session: AsyncSession,
    *,
    workspace_id: str,
    kind: str,
    verdict: str,
    phone: str,
    purpose: str | None,
    reasons: Iterable[str],
    exempt: bool,
    checks: list[dict[str, Any]],
    actor: str,
    gate_version: str = GATE_VERSION,
    brief_id: str | None = None,
    attempt_id: str | None = None,
    call_id: str | None = None,
    occurred_at: datetime | None = None,
) -> int:
    """Insert one audit row in the caller's transaction and return its id."""
    row = ComplianceAudit(
        workspace_id=workspace_id,
        kind=kind,
        verdict=verdict,
        phone=phone,
        purpose=purpose,
        reason_codes=[str(r) for r in reasons],
        exempt=exempt,
        checks=checks,
        actor=actor,
        gate_version=gate_version,
        brief_id=brief_id,
        attempt_id=attempt_id,
        call_id=call_id,
    )
    if occurred_at is not None:
        row.occurred_at = occurred_at
    session.add(row)
    await session.flush()
    return row.id
