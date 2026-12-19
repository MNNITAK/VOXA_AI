"""0016: deliveries in flight, proof of our own network, purge of finished jobs

ARCHITECTURE §5.6 and §8. Additive.

* ``webhook_deliveries.leased_until``: a request is running, in whichever process.
* ``webhook_deliveries.answered_at`` and ``webhook_subscriptions.trouble_since``:
  an endpoint that cannot be reached is blamed only while others can be.
* Index for deleting finished jobs.

Revision ID: 0016
Revises: 0015
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0016"
down_revision: Union[str, Sequence[str], None] = "0015"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    for column in ("leased_until", "answered_at"):
        op.add_column("webhook_deliveries", sa.Column(column, sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "webhook_subscriptions", sa.Column("trouble_since", sa.DateTime(timezone=True), nullable=True)
    )
    op.create_index(
        "ix_deliveries_answered", "webhook_deliveries", ["answered_at"],
        postgresql_where=sa.text("answered_at IS NOT NULL"),
    )
    op.create_index(
        "ix_jobs_finished", "jobs", ["finished_at"], postgresql_where=sa.text("finished_at IS NOT NULL")
    )


def downgrade() -> None:
    op.drop_index("ix_jobs_finished", table_name="jobs")
    op.drop_index("ix_deliveries_answered", table_name="webhook_deliveries")
    op.drop_column("webhook_subscriptions", "trouble_since")
    for column in ("answered_at", "leased_until"):
        op.drop_column("webhook_deliveries", column)
