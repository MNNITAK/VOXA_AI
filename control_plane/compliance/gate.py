"""The compliance gate: ``can_dial`` / ``can_transfer`` (ARCHITECTURE §6). Signatures frozen in W0-1.

One choke point (A7): every PSTN dial asks :func:`can_dial`, which returns a
:class:`Decision` and, on ``allow``, a :class:`~control_plane.compliance.permit.DialPermit`
bound to the attempt. Every decision is written to ``compliance_audit``.

**W0-1 ships a stub gate that allows and audits.** The sixteen checks of §6.2
(kill switch, trust, caller ID, pools, caps, concurrency, DNC/DND, hours,
frequency, disclosure, …), the global → workspace → phone advisory locks and
the per-call spend reservation are F3's. Until then the stub keeps today's
dial path working while making every dial visible in the audit table.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import TYPE_CHECKING, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.compliance.audit import record_decision
from control_plane.compliance.permit import DialPermit, issue_permit
from core.briefs.contract import BriefKind, Purpose
from core.config.enums import StrEnum

if TYPE_CHECKING:
    from control_plane.db.models import Call

logger = logging.getLogger(__name__)

#: Bumped whenever the set or order of checks changes; stored on every audit row.
GATE_VERSION = "w0-1-stub"

Verdict = Literal["allow", "defer", "block"]
DecisionKind = Literal["dial", "transfer", "verification"]


class ReasonCode(StrEnum):
    """Every reason the gate may give (§6.2). Stable strings: stored in audit rows."""

    DIALING_PAUSED = "DIALING_PAUSED"
    WORKSPACE_SUSPENDED = "WORKSPACE_SUSPENDED"
    INVALID_NUMBER = "INVALID_NUMBER"
    COUNTRY_NOT_ALLOWED = "COUNTRY_NOT_ALLOWED"
    CALLER_ID_NOT_REGISTERED = "CALLER_ID_NOT_REGISTERED"
    NOT_APPROVED = "NOT_APPROVED"
    GLOBAL_POOL_EXHAUSTED = "GLOBAL_POOL_EXHAUSTED"
    USER_CAP_CALLS = "USER_CAP_CALLS"
    USER_CAP_MINUTES = "USER_CAP_MINUTES"
    USER_CAP_USD = "USER_CAP_USD"
    USER_CAP_TARGETS = "USER_CAP_TARGETS"
    CONCURRENCY = "CONCURRENCY"
    ON_DNC = "ON_DNC"
    DND_REGISTERED = "DND_REGISTERED"
    OUTSIDE_HOURS = "OUTSIDE_HOURS"
    FREQ_CAP_24H = "FREQ_CAP_24H"
    FREQ_CAP_7D = "FREQ_CAP_7D"
    FREQ_CAP_IN_FLIGHT = "FREQ_CAP_IN_FLIGHT"
    SELF_CAP = "SELF_CAP"
    VERIFY_CAP = "VERIFY_CAP"
    AGENT_NOT_READY = "AGENT_NOT_READY"
    DISCLOSURE_REQUIRED = "DISCLOSURE_REQUIRED"
    # Transfers (§6.6).
    TRANSFER_DESTINATION_NOT_ALLOWED = "TRANSFER_DESTINATION_NOT_ALLOWED"


@dataclass(frozen=True)
class DialRequest:
    """Everything the gate needs to decide one dial. Built by the dialer (or the
    legacy ``launch`` adapter); never from client input directly."""

    call_id: str
    attempt_id: str | None
    phone: str
    #: ``phone_numbers.id`` used as caller ID; None means the shared DID.
    caller_id_number_id: str | None
    #: The brief's requested purpose; the gate derives the effective one (§4.2).
    requested_purpose: Purpose | None
    self_demo: bool
    workspace_id: str
    user_id: str | None
    agent_id: str | None
    brief_id: str | None
    contact_id: str | None
    #: ``user:<id>`` / ``system:<reason>`` / ``admin:<id>`` / ``api:<route>``.
    actor: str
    is_admin_actor: bool
    recipient_tz: str | None
    disclose_ai: bool
    #: Brief-level calling window, in ``recipient_tz``; the global one applies too.
    window: tuple[time, time] | None
    now: datetime
    #: Optional context for checks and audit (``survey`` is promotional, a
    #: wake-up may ring outside hours, and the spend reservation is bounded by
    #: the call's length). None on paths that have no brief.
    kind: BriefKind | None = None
    preset: str | None = None
    max_duration_s: int | None = None


@dataclass(frozen=True)
class Decision:
    verdict: Verdict
    reasons: tuple[ReasonCode, ...] = ()
    effective_purpose: Purpose | None = None
    #: True when a check was skipped because the target is exempt (e.g. self).
    exempt: bool = False
    #: For ``defer``: when to try again.
    retry_at: datetime | None = None
    audit_id: int | None = None
    #: Present only on ``allow`` dial decisions.
    permit: DialPermit | None = None
    #: Present only on ``allow`` transfer decisions: the number the label resolved to.
    destination_e164: str | None = None
    checks: tuple[dict, ...] = field(default=(), compare=False)

    @property
    def allowed(self) -> bool:
        return self.verdict == "allow"


async def can_dial(session: AsyncSession, req: DialRequest) -> Decision:
    """Decide one dial and audit it.

    Contract (frozen): takes the global → ``ws:{id}`` → ``phone:{e164}``
    advisory locks (F3), runs the checks of §6.2 in order, writes one
    ``compliance_audit`` row in ``session``'s transaction, and on ``allow``
    returns a permit bound to ``(attempt_id, call_id, phone)``.

    W0-1 stub: always ``allow``; effective purpose is the requested one (or
    ``service``). It still audits, so every dial is on record.
    """
    purpose: Purpose = req.requested_purpose or "service"
    permit = issue_permit(attempt_id=req.attempt_id, call_id=req.call_id, phone=req.phone, now=req.now)
    checks = ({"check": "stub", "result": "allow", "gate_version": GATE_VERSION},)
    audit_id = await record_decision(
        session,
        workspace_id=req.workspace_id,
        kind="dial",
        verdict="allow",
        phone=req.phone,
        purpose=purpose,
        reasons=(),
        exempt=False,
        checks=list(checks),
        actor=req.actor,
        brief_id=req.brief_id,
        attempt_id=req.attempt_id,
        call_id=req.call_id,
        gate_version=GATE_VERSION,
        occurred_at=req.now,
    )
    return Decision(
        verdict="allow",
        effective_purpose=purpose,
        audit_id=audit_id,
        permit=permit,
        checks=checks,
    )


async def can_transfer(
    session: AsyncSession, call: Call, destination: str, *, now: datetime
) -> Decision:
    """Decide a live transfer (§6.6). Frozen signature; implemented by F3.

    ``destination`` is a *label* (``owner``, ``helpline``, ``front_desk``)
    mapped server-side to a number, never a raw number from the LLM. Allowed:
    the user's own verified phones and ``HELPLINE_NUMBER`` always; anything else
    only for approved workspaces with a registered DID, through the full gate
    with purpose ``service``, including calling hours, which is what ``now`` is
    for. An ``allow`` carries the resolved number in ``destination_e164``; every
    other verdict leaves it None, so the caller cannot dial a refused one. Writes a ``compliance_audit`` row of kind
    ``transfer``.
    """
    raise NotImplementedError("can_transfer is implemented by F3 (feat/f3-compliance-gate)")


__all__ = [
    "GATE_VERSION",
    "Decision",
    "DecisionKind",
    "DialRequest",
    "ReasonCode",
    "Verdict",
    "can_dial",
    "can_transfer",
]
