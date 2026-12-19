"""Event types (ARCHITECTURE §8). Frozen in W0-1: add members, never rename.

Values are the strings stored in ``events.type`` and sent to webhook
subscribers, so they are part of the public contract. ``system.*`` events
are admin-only and never delivered to workspace webhooks.
"""

from __future__ import annotations

from core.config.enums import StrEnum


class EventType(StrEnum):
    # -- calls ----------------------------------------------------------------
    CALL_STARTED = "call.started"
    CALL_NOT_ANSWERED = "call.not_answered"
    CALL_ENDED = "call.ended"
    CALL_ANALYZED = "call.analyzed"
    CALL_FAILED = "call.failed"
    # -- briefs ---------------------------------------------------------------
    BRIEF_CREATED = "brief.created"
    BRIEF_SCHEDULED = "brief.scheduled"
    BRIEF_DIALING = "brief.dialing"
    BRIEF_COMPLETED = "brief.completed"
    BRIEF_FAILED = "brief.failed"
    BRIEF_CANCELLED = "brief.cancelled"
    # -- leads ----------------------------------------------------------------
    LEAD_CREATED = "lead.created"
    LEAD_SCORED = "lead.scored"
    LEAD_UPDATED = "lead.updated"
    # -- compliance -----------------------------------------------------------
    COMPLIANCE_BLOCKED = "compliance.blocked"
    OPT_OUT_RECORDED = "opt_out.recorded"
    OPT_OUT_UNCONFIRMED = "opt_out.unconfirmed"
    DISCLOSURE_COMPLETED = "disclosure.completed"
    # -- personal / business --------------------------------------------------
    PAYMENT_RECEIVED = "payment.received"
    TASK_CREATED = "task.created"
    DEFERRED_REPORT_READY = "deferred.report_ready"
    CONNECTOR_ERROR = "connector.error"
    PIN_LOCKED = "pin.locked"
    USAGE_CAP_REACHED = "usage.cap_reached"
    # -- system (admin only) --------------------------------------------------
    SYSTEM_JOB_DEAD = "system.job_dead"
    SYSTEM_DIALING_PAUSED = "system.dialing_paused"
    SYSTEM_SPIKE_BREAKER = "system.spike_breaker"
    SYSTEM_WORKER_LOST = "system.worker_lost"

    @property
    def admin_only(self) -> bool:
        return self.value.startswith("system.")

    @property
    def family(self) -> str:
        """``call``, ``brief``, … - the prefix subscribers filter on (``call.*``)."""
        return self.value.split(".", 1)[0]
