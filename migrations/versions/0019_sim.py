"""0019: quality checks of an agent in simulated calls

ARCHITECTURE §3.3, §11.2 B2. Additive.

Revision ID: 0019
Revises: 0018
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0019"
down_revision: Union[str, Sequence[str], None] = "0018"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: Created by this revision, in dependency order.
TABLES = ["sim_runs", "sim_results"]


def upgrade() -> None:
    op.create_table('sim_runs',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('agent_id', sa.String(length=36), nullable=False),
    sa.Column('agent_version', sa.Integer(), nullable=False),
    sa.Column('agent_config', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.Column('status', sa.String(length=16), server_default='queued', nullable=False),
    sa.Column('personas', postgresql.JSONB(astext_type=sa.Text()), server_default='[]', nullable=False),
    sa.Column('total', sa.Integer(), nullable=False),
    sa.Column('passed', sa.Integer(), server_default='0', nullable=False),
    sa.Column('failed', sa.Integer(), server_default='0', nullable=False),
    sa.Column('cost_usd', sa.Float(), server_default='0', nullable=False),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.ForeignKeyConstraint(['agent_id'], ['agents.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_sim_runs_agent_id'), 'sim_runs', ['agent_id'], unique=False)
    op.create_index('ix_sim_runs_list', 'sim_runs', ['workspace_id', 'created_at'], unique=False)
    op.create_index(op.f('ix_sim_runs_workspace_id'), 'sim_runs', ['workspace_id'], unique=False)
    op.create_table('sim_results',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('run_id', sa.String(length=36), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('seq', sa.Integer(), nullable=False),
    sa.Column('persona', sa.String(length=48), nullable=False),
    sa.Column('verdict', sa.String(length=8), nullable=False),
    sa.Column('failures', postgresql.JSONB(astext_type=sa.Text()), server_default='[]', nullable=False),
    sa.Column('transcript', postgresql.JSONB(astext_type=sa.Text()), server_default='[]', nullable=False),
    sa.Column('metrics', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.Column('cost_usd', sa.Float(), server_default='0', nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.ForeignKeyConstraint(['run_id'], ['sim_runs.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('run_id', 'seq', name='uq_sim_result_seq')
    )
    op.create_index(op.f('ix_sim_results_workspace_id'), 'sim_results', ['workspace_id'], unique=False)
    _post_upgrade()


def downgrade() -> None:
    for table in reversed(TABLES):
        op.drop_table(table)


# --------------------------------------------------------------------------- #
#  Hand-written steps
# --------------------------------------------------------------------------- #


def _post_upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'voxa_app') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE
              ON sim_runs, sim_results
              TO voxa_app;
          END IF;
        END $$;
        """
    )
