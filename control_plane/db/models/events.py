"""Event outbox and webhooks (migration 0011, ARCHITECTURE §8).

``emit()`` writes an ``events`` row in the caller's transaction (outbox) and
NOTIFYs; the scheduler's ``outbox_loop`` fans it out to internal handler jobs
and to the same workspace's ``webhook_subscriptions``. ``webhook_receipts``
dedupes *inbound* provider hooks (Razorpay, Telegram).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from control_plane.db.models.base import (
    Base,
    OptionalWorkspaceMixin,
    PlatformMixin,
    TimestampMixin,
    WorkspaceMixin,
    _now,
    _uuid,
)


class Event(Base, OptionalWorkspaceMixin):
    """An outbox row. ``workspace_id`` is NULL only for ``system.*`` events
    (admin-only), which a tenant scope must never see: ``OptionalWorkspaceMixin``."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    event_uid: Mapped[str] = mapped_column(String(36), default=_uuid, unique=True)
    #: An :class:`control_plane.events.types.EventType` value.
    type: Mapped[str] = mapped_column(String(48), nullable=False)
    subject_type: Mapped[str | None] = mapped_column(String(32))
    subject_id: Mapped[str | None] = mapped_column(String(36))
    payload: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: Failed tries to dispatch it, and when the next one is due (NULL: now).
    dispatch_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    next_dispatch_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dispatch_error: Mapped[str | None] = mapped_column(String(80))
    #: Given up: never dispatched. Admins are told (``system.event_dead``).
    dead_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: The transaction that wrote it, and the oldest one running at that moment.
    #: Ids are not in commit order; with these a reader can tell what it may
    #: have missed (``GET /events?after=``).
    tx: Mapped[int] = mapped_column(
        BigInteger, server_default=text("((pg_current_xact_id())::text)::bigint")
    )
    tx_floor: Mapped[int] = mapped_column(
        BigInteger, server_default=text("((pg_snapshot_xmin(pg_current_snapshot()))::text)::bigint")
    )

    __table_args__ = (
        Index(
            "ix_events_undispatched",
            "id",
            postgresql_where=text("dispatched_at IS NULL AND dead_at IS NULL"),
        ),
        Index("ix_events_occurred", "occurred_at"),
        Index("ix_events_workspace_occurred", "workspace_id", "occurred_at"),
        Index("ix_events_workspace_type", "workspace_id", "type", "occurred_at"),
    )


class WebhookSubscription(Base, TimestampMixin, WorkspaceMixin):
    """At most 10 per workspace; auto-disabled after 20 consecutive failures."""

    __tablename__ = "webhook_subscriptions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    url: Mapped[str] = mapped_column(Text, nullable=False)
    description: Mapped[str] = mapped_column(String(255), default="", server_default="")
    #: Event types (or ``prefix.*``) this endpoint receives.
    event_types: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    #: Fernet ciphertext of the HMAC signing secret.
    secret_ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    secret_hint: Mapped[str] = mapped_column(String(16), default="", server_default="")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    #: Answers in a row that took too long (``events.webhooks.SLOW_S``).
    consecutive_slow: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    #: The first bad result since the last good one.
    trouble_since: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    disabled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    disabled_reason: Mapped[str | None] = mapped_column(Text)


class WebhookDelivery(Base, TimestampMixin, WorkspaceMixin):
    __tablename__ = "webhook_deliveries"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    subscription_id: Mapped[str] = mapped_column(
        ForeignKey("webhook_subscriptions.id", ondelete="CASCADE"), nullable=False
    )
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"), nullable=False)
    #: pending / delivered / failed / dead.
    status: Mapped[str] = mapped_column(String(16), default="pending", server_default="pending")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: Until then a request for it may be running, in whichever process.
    leased_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    #: The last quick answer, whatever it said: proof that our network works.
    answered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_status_code: Mapped[int | None] = mapped_column(Integer)
    last_error: Mapped[str | None] = mapped_column(Text)
    delivered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    __table_args__ = (
        UniqueConstraint("subscription_id", "event_id", name="uq_delivery_subscription_event"),
        Index("ix_deliveries_event", "event_id"),
        Index("ix_deliveries_answered", "answered_at", postgresql_where=text("answered_at IS NOT NULL")),
        Index(
            "ix_deliveries_due",
            "next_attempt_at",
            postgresql_where=text("status = 'pending'"),
        ),
    )


class WebhookReceipt(Base, PlatformMixin):
    """Inbound hook dedupe (finding 23): one row per provider event id."""

    __tablename__ = "webhook_receipts"

    provider: Mapped[str] = mapped_column(String(32), primary_key=True)
    event_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
