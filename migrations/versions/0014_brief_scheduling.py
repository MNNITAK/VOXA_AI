"""0014: brief priority, since when it is put off or failing, refused attempts,
occurrences of series

ARCHITECTURE §5.2, §5.3.

Revision ID: 0014
Revises: 0013
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op


revision: str = "0014"
down_revision: Union[str, Sequence[str], None] = "0013"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("call_briefs", sa.Column("deferred_since", sa.DateTime(timezone=True), nullable=True))
    op.add_column("call_briefs", sa.Column("failing_since", sa.DateTime(timezone=True), nullable=True))
    op.add_column("call_briefs", sa.Column("priority", sa.Integer(), server_default="100", nullable=False))
    op.add_column("call_briefs", sa.Column("occurrence_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("call_briefs", sa.Column("series_version", sa.Integer(), nullable=True))
    op.add_column("brief_attempts", sa.Column("refused_at", sa.DateTime(timezone=True), nullable=True))


def downgrade() -> None:
    op.drop_column("brief_attempts", "refused_at")
    op.drop_column("call_briefs", "series_version")
    op.drop_column("call_briefs", "occurrence_at")
    op.drop_column("call_briefs", "priority")
    op.drop_column("call_briefs", "failing_since")
    op.drop_column("call_briefs", "deferred_since")
