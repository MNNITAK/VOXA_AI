"""Event types (ARCHITECTURE §8). Frozen in W0-1: add members, never rename.

Values are the strings stored in ``events.type`` and sent to webhook
subscribers, so they are part of the public contract. ``system.*`` events
are admin-only and never delivered to workspace webhooks.
"""

from __future__ import annotations

from collections.abc import Iterable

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
    #: A webhook endpoint failed too often and was switched off.
    WEBHOOK_DISABLED = "webhook.disabled"
    #: A message for the owner that somebody asked for (``notify_owner``).
    NOTIFICATION_CREATED = "notification.created"
    USAGE_CAP_REACHED = "usage.cap_reached"
    PHONE_VERIFIED = "phone.verified"
    #: Another account wants a phone that is verified here. Payload: ``phone_id``,
    #: ``label``, ``until`` (when it is theirs unless blocked).
    PHONE_CLAIM_REQUESTED = "phone.claim_requested"
    NOTE_CREATED = "note.created"
    TASK_COMPLETED = "task.completed"
    #: An agent had no answer and promised one. Payload: ``question``, ``call_id``, ``contact_id``.
    CALLBACK_REQUESTED = "callback.requested"
    #: Payload: ``start``, ``end``, ``caller_name``, ``purpose``, ``phone_number``, ``call_id``.
    APPOINTMENT_BOOKED = "appointment.booked"
    KNOWLEDGE_INGESTED = "knowledge.ingested"
    #: Payload: ``title`` and ``error``, a sentence for the owner.
    KNOWLEDGE_FAILED = "knowledge.failed"
    #: Payload: ``agent_id``, ``passed``, ``failed``, ``total``.
    QUALITY_CHECK_COMPLETED = "quality_check.completed"
    #: The owner's daily summary. Payload: ``day`` and its figures.
    DIGEST_READY = "digest.ready"
    # -- system (admin only) --------------------------------------------------
    SYSTEM_JOB_DEAD = "system.job_dead"
    SYSTEM_EVENT_DEAD = "system.event_dead"
    SYSTEM_DIALING_PAUSED = "system.dialing_paused"
    SYSTEM_SPIKE_BREAKER = "system.spike_breaker"
    #: 50 % or 80 % of the platform's lifetime budget is spent.
    SYSTEM_BUDGET_WARNING = "system.budget_warning"
    SYSTEM_WORKER_LOST = "system.worker_lost"

    @property
    def admin_only(self) -> bool:
        return self.value.startswith("system.")

    @property
    def family(self) -> str:
        """``call``, ``brief``, … - the prefix subscribers filter on (``call.*``)."""
        return self.value.split(".", 1)[0]


#: Nothing emits these yet. A feature that does says so in its ``Feature.emits``;
#: until then ``GET /webhooks/event-types`` leaves them out.
RESERVED: frozenset[EventType] = frozenset({
    EventType.LEAD_CREATED,
    EventType.LEAD_SCORED,
    EventType.LEAD_UPDATED,
    EventType.PHONE_VERIFIED,
    EventType.PHONE_CLAIM_REQUESTED,
    EventType.NOTE_CREATED,
    EventType.TASK_COMPLETED,
    EventType.CALLBACK_REQUESTED,
    EventType.KNOWLEDGE_INGESTED,
    EventType.KNOWLEDGE_FAILED,
    EventType.QUALITY_CHECK_COMPLETED,
    EventType.DIGEST_READY,
    EventType.DEFERRED_REPORT_READY,
})


#: What a subscription may ask for: ``*``, a family (``call.*``) or one type.
SUBSCRIBABLE: frozenset[str] = frozenset(
    {"*"}
    | {f"{t.family}.*" for t in EventType if not t.admin_only}
    | {t.value for t in EventType if not t.admin_only}
)


def matches(event_type: str, wanted: Iterable[str]) -> bool:
    """Whether a subscription to ``wanted`` gets an event of this type."""
    if event_type.startswith("system."):
        return False
    return bool({"*", event_type, f"{event_type.split('.', 1)[0]}.*"} & set(wanted))
