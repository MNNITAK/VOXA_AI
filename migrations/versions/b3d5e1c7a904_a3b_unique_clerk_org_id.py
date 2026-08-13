"""A3b: unique clerk_org_id, for safe first-time sign-in provisioning

Auto-provisioning creates a workspace when an organisation has none. Two browser
tabs finishing sign-in at the same moment would each see "none" and each create
one, and ``workspace_for_org`` reads the column with ``scalar_one_or_none`` - so
the second row turns every subsequent sign-in for that tenant into a 500.

Making the index unique moves that race into the database, where the loser gets
an IntegrityError and re-reads the winner's row. Both backends allow repeated
NULLs, so the default workspace and every hand-created one are unaffected.

Revision ID: b3d5e1c7a904
Revises: a2f124b82612
"""

from typing import Sequence, Union

from alembic import op

revision: str = "b3d5e1c7a904"
down_revision: Union[str, Sequence[str], None] = "a2f124b82612"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # Batch mode so SQLite gets a table rebuild; a no-op wrapper on Postgres.
    with op.batch_alter_table("workspaces", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_workspaces_clerk_org_id"))
        batch_op.create_index(
            batch_op.f("ix_workspaces_clerk_org_id"), ["clerk_org_id"], unique=True
        )


def downgrade() -> None:
    with op.batch_alter_table("workspaces", schema=None) as batch_op:
        batch_op.drop_index(batch_op.f("ix_workspaces_clerk_org_id"))
        batch_op.create_index(
            batch_op.f("ix_workspaces_clerk_org_id"), ["clerk_org_id"], unique=False
        )
