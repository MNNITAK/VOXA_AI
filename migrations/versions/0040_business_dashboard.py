"""0040: indexes for the owner's dashboard

ARCHITECTURE §11.2 B5. Additive. ``ix_calls_business`` has every column that the
figures of a period need, so that a call's wide row is not read.

Revision ID: 0040
Revises: 0026
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0040"
down_revision: Union[str, Sequence[str], None] = "0026"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_index(
        "ix_calls_business", "calls", ["workspace_id", "created_at"],
        postgresql_include=[
            "direction", "status", "outcome", "answered_at", "language", "duration_s", "cost_total",
            "principal", "redacted", "agent_id", "brief_id",
        ],
    )
    op.create_index("ix_events_workspace_type", "events", ["workspace_id", "type", "occurred_at"])
    op.create_index(
        "ix_briefs_self_demo", "call_briefs", ["workspace_id"], postgresql_where=sa.text("self_demo IS true")
    )
    op.create_index("ix_leads_created", "leads", ["workspace_id", "created_at"])


def downgrade() -> None:
    op.drop_index("ix_leads_created", table_name="leads")
    op.drop_index("ix_briefs_self_demo", table_name="call_briefs")
    op.drop_index("ix_events_workspace_type", table_name="events")
    op.drop_index("ix_calls_business", table_name="calls")
