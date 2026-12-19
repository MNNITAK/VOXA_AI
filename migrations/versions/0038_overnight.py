"""0038: what each item of an overnight list may do, and what became of it

ARCHITECTURE §11.1 P4. Additive.

Revision ID: 0038
Revises: 0026
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0038"
down_revision: Union[str, Sequence[str], None] = "0026"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_AT = sa.DateTime(timezone=True)
BATCH = (
    ("source", lambda: sa.Column("source", sa.String(length=16), server_default="call", nullable=False)),
    ("start_at", lambda: sa.Column("start_at", _AT)),
    ("report_at", lambda: sa.Column("report_at", _AT)),
    ("stop_requested_at", lambda: sa.Column("stop_requested_at", _AT)),
)
STEP = (
    ("task_id", lambda: sa.Column("task_id", sa.String(length=36))),
    ("permission", lambda: sa.Column("permission", sa.Text())),
    ("action", lambda: sa.Column("action", postgresql.JSONB())),
    ("readback", lambda: sa.Column("readback", sa.Text())),
    ("allowed_at", lambda: sa.Column("allowed_at", _AT)),
    ("spent_at", lambda: sa.Column("spent_at", _AT)),
)


def upgrade() -> None:
    for _, column in BATCH:
        op.add_column("deferred_batches", column())
    for _, column in STEP:
        op.add_column("deferred_task_runs", column())


def downgrade() -> None:
    for name, _ in reversed(STEP):
        op.drop_column("deferred_task_runs", name)
    for name, _ in reversed(BATCH):
        op.drop_column("deferred_batches", name)
