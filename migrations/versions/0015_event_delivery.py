"""0015: event retries, gap-free reading, slow endpoints, retention

ARCHITECTURE §8. Additive.

* ``events``: attempts, backoff and a dead state for dispatching; the writing
  transaction and the oldest one running then, so that ``GET /events?after=``
  cannot skip an event that was committed late.
* ``webhook_subscriptions.consecutive_slow``.
* Indexes for the purge of old rows, and for calls whose analysis is pending.

Numbered 0015 because 0014 is taken by the scheduler's branch. Whoever merges
second points ``down_revision`` at the other one.

Revision ID: 0015
Revises: 0013
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: Union[str, Sequence[str], None] = "0013"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_WAITING = sa.text("dispatched_at IS NULL")
_WAITING_ALIVE = sa.text("dispatched_at IS NULL AND dead_at IS NULL")


def upgrade() -> None:
    op.add_column("events", sa.Column("dispatch_attempts", sa.Integer(), server_default="0", nullable=False))
    op.add_column("events", sa.Column("next_dispatch_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("events", sa.Column("dispatch_error", sa.String(length=80), nullable=True))
    op.add_column("events", sa.Column("dead_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "events",
        sa.Column(
            "tx", sa.BigInteger(), server_default=sa.text("((pg_current_xact_id())::text)::bigint"), nullable=False
        ),
    )
    op.add_column(
        "events",
        sa.Column(
            "tx_floor",
            sa.BigInteger(),
            server_default=sa.text("((pg_snapshot_xmin(pg_current_snapshot()))::text)::bigint"),
            nullable=False,
        ),
    )
    op.drop_index("ix_events_undispatched", table_name="events")
    op.create_index("ix_events_undispatched", "events", ["id"], postgresql_where=_WAITING_ALIVE)
    op.create_index("ix_events_occurred", "events", ["occurred_at"])
    op.create_index("ix_deliveries_event", "webhook_deliveries", ["event_id"])
    op.add_column(
        "webhook_subscriptions", sa.Column("consecutive_slow", sa.Integer(), server_default="0", nullable=False)
    )
    op.create_index(
        "ix_calls_analysis_pending", "calls", ["finalised_at"],
        postgresql_where=sa.text("analysis_status = 'pending'"),
    )


def downgrade() -> None:
    op.drop_index("ix_calls_analysis_pending", table_name="calls")
    op.drop_column("webhook_subscriptions", "consecutive_slow")
    op.drop_index("ix_deliveries_event", table_name="webhook_deliveries")
    op.drop_index("ix_events_occurred", table_name="events")
    op.drop_index("ix_events_undispatched", table_name="events")
    op.create_index("ix_events_undispatched", "events", ["id"], postgresql_where=_WAITING)
    for column in ("tx_floor", "tx", "dead_at", "dispatch_error", "next_dispatch_at", "dispatch_attempts"):
        op.drop_column("events", column)
