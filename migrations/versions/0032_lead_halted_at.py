"""0032: when a lead last said no, booked, was closed or was paused

Calls the owner had planned before that moment are cancelled, later ones stand.
Additive.

Revision ID: 0032
Revises: 0031
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0032"
down_revision: Union[str, Sequence[str], None] = "0031"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("leads", sa.Column("halted_at", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("leads", "halted_at")
