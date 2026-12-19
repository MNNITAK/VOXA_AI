"""Evidence that the person was told they talk to an AI (ARCHITECTURE §6.4).

``notified`` is written only when the worker reports that the disclosure played
to its end. A call that was answered and ended without that report gets
``not_delivered``: having meant to say it proves nothing.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.compliance.signals import notify
from control_plane.db.models import BriefAttempt, Call, ConsentRecord
from control_plane.events.types import EventType
from core.config.enums import CallDirection

NOTIFIED, NOT_DELIVERED = "notified", "not_delivered"


async def _recorded(session: AsyncSession, call_id: str) -> set[str]:
    rows = await session.execute(
        select(ConsentRecord.status).where(
            ConsentRecord.kind == "ai_disclosure", ConsentRecord.evidence["call_id"].astext == call_id
        )
    )
    return set(rows.scalars())


def _write(session: AsyncSession, call: Call, status: str, at: datetime) -> None:
    config = ((call.call_metadata or {}).get("plan") or {}).get("agent_config") or {}
    kinds = ["ai_disclosure", *(["recording"] if config.get("record_call") else [])]
    for kind in kinds:
        session.add(
            ConsentRecord(
                workspace_id=call.workspace_id, phone=call.phone_number, contact_id=call.contact_id, kind=kind,
                status=status, method="spoken", evidence={"call_id": call.id}, recorded_at=at,
            )
        )


async def completed(session: AsyncSession, call: Call, *, at: datetime) -> bool:
    """The disclosure was heard. False if that is on record already. Lock the call first."""
    if not call.phone_number or NOTIFIED in await _recorded(session, call.id):
        return False
    _write(session, call, NOTIFIED, at)
    await session.flush()
    await notify(session, EventType.DISCLOSURE_COMPLETED, subject_type="call", subject_id=call.id)
    return True


async def settle(session: AsyncSession, call: Call, attempt: BriefAttempt | None, *, at: datetime) -> None:
    """The call is over: if it was answered and nobody reported a disclosure, say so."""
    if (
        call.direction != CallDirection.OUTBOUND
        or attempt is None
        or call.answered_at is None
        or attempt.effective_purpose == "personal_self"
        or await _recorded(session, call.id)
    ):
        return
    _write(session, call, NOT_DELIVERED, at)


__all__ = ["NOTIFIED", "NOT_DELIVERED", "completed", "settle"]
