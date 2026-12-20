"""0008: jobs, rate_limits, system_flags, usage_ledger

ARCHITECTURE §3.2 / §3.3. Generated from the models with ``alembic
revision --autogenerate`` and edited; data steps are hand-written below.

Backfill: usage_ledger rows (calls / seconds / usd) for calls created today
(IST), so today's caps count calls placed before the upgrade.

Revision ID: 0008
Revises: 0007
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "0008"
down_revision: Union[str, Sequence[str], None] = "0007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: Created by this revision, in dependency order.
TABLES = ['jobs', 'rate_limits', 'system_flags', 'usage_ledger']


def upgrade() -> None:
    _pre_upgrade()
    op.create_table('jobs',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=True),
    sa.Column('kind', sa.String(length=64), nullable=False),
    sa.Column('payload', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.Column('run_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('priority', sa.Integer(), server_default='100', nullable=False),
    sa.Column('status', sa.String(length=16), server_default='queued', nullable=False),
    sa.Column('attempts', sa.Integer(), server_default='0', nullable=False),
    sa.Column('max_attempts', sa.Integer(), server_default='5', nullable=False),
    sa.Column('lease_owner', sa.String(length=64), nullable=True),
    sa.Column('lease_until', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_error', sa.Text(), nullable=True),
    sa.Column('idempotency_key', sa.String(length=255), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('idempotency_key')
    )
    op.create_index('ix_jobs_queued', 'jobs', ['priority', 'run_at'], unique=False, postgresql_where=sa.text("status = 'queued'"))
    op.create_index('ix_jobs_running_lease', 'jobs', ['lease_until'], unique=False, postgresql_where=sa.text("status = 'running'"))
    op.create_index('ix_jobs_workspace_kind', 'jobs', ['workspace_id', 'kind'], unique=False)
    op.create_table('rate_limits',
    sa.Column('key', sa.String(length=200), nullable=False),
    sa.Column('window_start', sa.DateTime(timezone=True), nullable=False),
    sa.Column('count', sa.Integer(), server_default='0', nullable=False),
    sa.PrimaryKeyConstraint('key', 'window_start')
    )
    op.create_table('system_flags',
    sa.Column('key', sa.String(length=64), nullable=False),
    sa.Column('value', postgresql.JSONB(astext_type=sa.Text()), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('key')
    )
    op.create_table('usage_ledger',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
    sa.Column('day', sa.Date(), nullable=False),
    sa.Column('source_kind', sa.String(length=16), nullable=False),
    sa.Column('source_id', sa.String(length=64), nullable=False),
    sa.Column('category', sa.String(length=16), nullable=False),
    sa.Column('pool', sa.String(length=16), nullable=False),
    sa.Column('amount', sa.Numeric(precision=18, scale=6), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('source_kind', 'source_id', 'category', name='uq_usage_source')
    )
    op.create_index('ix_usage_day_pool', 'usage_ledger', ['day', 'pool'], unique=False)
    op.create_index(op.f('ix_usage_ledger_workspace_id'), 'usage_ledger', ['workspace_id'], unique=False)
    op.create_index('ix_usage_workspace_day', 'usage_ledger', ['workspace_id', 'day'], unique=False)
    _post_upgrade()


def downgrade() -> None:
    for table in reversed(TABLES):
        op.drop_table(table)
    _post_downgrade()


# --------------------------------------------------------------------------- #
#  Hand-written steps
# --------------------------------------------------------------------------- #


def _pre_upgrade() -> None:
    pass


def _post_upgrade() -> None:
    # Ledger rows for today's calls (IST day). Absolute values per source, so
    # re-running is a no-op (ON CONFLICT on the per-source unique key).
    op.execute(
        """
        INSERT INTO usage_ledger
            (workspace_id, day, source_kind, source_id, category, pool, amount, updated_at)
        SELECT c.workspace_id,
               (c.created_at AT TIME ZONE 'Asia/Kolkata')::date,
               CASE WHEN c.direction = 'web' THEN 'web_call' ELSE 'call' END,
               c.id,
               cat.category,
               CASE WHEN c.workspace_id = 'platform' THEN 'platform'
                    WHEN w.trust_level = 'approved' THEN 'approved'
                    ELSE 'sandbox' END,
               CASE cat.category WHEN 'calls' THEN 1
                                 WHEN 'seconds' THEN COALESCE(c.duration_s, 0)
                                 ELSE COALESCE(c.cost_total, 0) END,
               now()
        FROM calls c
        JOIN workspaces w ON w.id = c.workspace_id
        CROSS JOIN (VALUES ('calls'), ('seconds'), ('usd')) AS cat(category)
        WHERE (c.created_at AT TIME ZONE 'Asia/Kolkata')::date
              = (now() AT TIME ZONE 'Asia/Kolkata')::date
          AND c.status NOT IN ('scheduled', 'queued')
        ON CONFLICT ON CONSTRAINT uq_usage_source DO NOTHING
        """
    )


def _post_downgrade() -> None:
    pass
