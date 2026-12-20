"""0043: which agent answers when the user calls the shared number

ARCHITECTURE §10. Additive: null is the personal assistant, as before.

Revision ID: 0043
Revises: 0038
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0043"
down_revision: Union[str, Sequence[str], None] = "0038"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("user_profile", sa.Column("inbound_agent_id", sa.String(length=36)))


def downgrade() -> None:
    op.drop_column("user_profile", "inbound_agent_id")
