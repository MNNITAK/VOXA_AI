"""0026: the language a quality check's verdicts are written in

ARCHITECTURE §11.2 B2. Additive.

Revision ID: 0026
Revises: 0020
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0026"
down_revision: Union[str, Sequence[str], None] = "0020"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "sim_runs", sa.Column("owner_language", sa.String(length=8), server_default="en", nullable=False)
    )


def downgrade() -> None:
    op.drop_column("sim_runs", "owner_language")
