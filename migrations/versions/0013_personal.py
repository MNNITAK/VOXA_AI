"""0013: vector extension; personal tables

ARCHITECTURE §3.2 / §3.3. Generated from the models with ``alembic
revision --autogenerate`` and edited; data steps are hand-written below.

Creates the ``vector`` extension (pgvector) for ``notes.embedding``; the
downgrade leaves the extension in place. ``voxa_owner`` may not create it, so
``scripts/db/bootstrap_roles.sql`` does that first as a superuser.

Revision ID: 0013
Revises: 0012
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql



class Vector(sa.types.UserDefinedType):
    """pgvector column type, local so the revision never depends on app code."""

    cache_ok = True

    def __init__(self, dim: int) -> None:
        self.dim = dim

    def get_col_spec(self, **kw) -> str:  # noqa: ANN003
        return f"VECTOR({self.dim})"


revision: str = "0013"
down_revision: Union[str, Sequence[str], None] = "0012"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: Created by this revision, in dependency order.
TABLES = ['user_profile', 'pin_attempts', 'user_phones', 'notes', 'tasks', 'deferred_batches', 'deferred_task_runs']


def upgrade() -> None:
    _pre_upgrade()
    op.create_table('user_profile',
    sa.Column('user_id', sa.String(length=36), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.Column('display_name', sa.String(length=160), nullable=True),
    sa.Column('timezone', sa.String(length=64), nullable=True),
    sa.Column('language', sa.String(length=16), nullable=True),
    sa.Column('voice_id', sa.String(length=64), nullable=True),
    sa.Column('greeting_style', sa.String(length=32), nullable=True),
    sa.Column('quiet_hours_start', sa.Time(), nullable=True),
    sa.Column('quiet_hours_end', sa.Time(), nullable=True),
    sa.Column('pin_hash', sa.String(length=255), nullable=True),
    sa.Column('require_pin_inbound', sa.Boolean(), server_default='true', nullable=False),
    sa.Column('personal_agent_id', sa.String(length=36), nullable=True),
    sa.Column('telegram_chat_id', sa.String(length=64), nullable=True),
    sa.Column('telegram_link_code_hash', sa.String(length=64), nullable=True),
    sa.Column('notify_email', sa.String(length=320), nullable=True),
    sa.Column('notify_prefs', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.Column('morning_report_at', sa.Time(), nullable=True),
    sa.Column('wakeup_retry_every_min', sa.Integer(), server_default='5', nullable=False),
    sa.Column('wakeup_max_attempts', sa.Integer(), server_default='3', nullable=False),
    sa.Column('escalation_phone_id', sa.String(length=36), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.ForeignKeyConstraint(['user_id'], ['users.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('user_id'),
    sa.UniqueConstraint('workspace_id')
    )
    op.create_table('pin_attempts',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
    sa.Column('user_id', sa.String(length=36), nullable=False),
    sa.Column('caller_e164', sa.String(length=32), nullable=False),
    sa.Column('call_id', sa.String(length=36), nullable=True),
    sa.Column('ok', sa.Boolean(), nullable=False),
    sa.Column('at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_pin_attempts_user_caller_at', 'pin_attempts', ['user_id', 'caller_e164', 'at'], unique=False)
    op.create_table('user_phones',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('user_id', sa.String(length=36), nullable=False),
    sa.Column('e164', sa.String(length=32), nullable=False),
    sa.Column('label', sa.String(length=64), server_default='', nullable=False),
    sa.Column('is_primary', sa.Boolean(), server_default='false', nullable=False),
    sa.Column('verified_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('pending_claim_until', sa.DateTime(timezone=True), nullable=True),
    sa.Column('code_hash', sa.String(length=255), nullable=True),
    sa.Column('code_expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('code_attempts', sa.Integer(), server_default='0', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_user_phones_e164', 'user_phones', ['e164'], unique=False)
    op.create_index(op.f('ix_user_phones_user_id'), 'user_phones', ['user_id'], unique=False)
    op.create_index(op.f('ix_user_phones_workspace_id'), 'user_phones', ['workspace_id'], unique=False)
    op.create_index('uq_user_phones_verified_e164', 'user_phones', ['e164'], unique=True, postgresql_where=sa.text('verified_at IS NOT NULL'))
    op.create_table('notes',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('user_id', sa.String(length=36), nullable=False),
    sa.Column('title', sa.String(length=255), nullable=True),
    sa.Column('body', sa.Text(), nullable=False),
    sa.Column('source', sa.String(length=16), server_default='dashboard', nullable=False),
    sa.Column('call_id', sa.String(length=36), nullable=True),
    sa.Column('tags', postgresql.JSONB(astext_type=sa.Text()), server_default='[]', nullable=False),
    sa.Column('tsv', postgresql.TSVECTOR(), sa.Computed("to_tsvector('simple'::regconfig, coalesce(title, '') || ' ' || body)", persisted=True), nullable=False),
    sa.Column('embedding', Vector(dim=384), nullable=True),
    sa.Column('embedded_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_notes_embedding', 'notes', ['embedding'], unique=False, postgresql_using='hnsw', postgresql_ops={'embedding': 'vector_cosine_ops'})
    op.create_index('ix_notes_tsv', 'notes', ['tsv'], unique=False, postgresql_using='gin')
    op.create_index(op.f('ix_notes_workspace_id'), 'notes', ['workspace_id'], unique=False)
    op.create_index('ix_notes_workspace_user', 'notes', ['workspace_id', 'user_id', 'created_at'], unique=False)
    op.create_table('tasks',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('user_id', sa.String(length=36), nullable=False),
    sa.Column('title', sa.String(length=500), nullable=False),
    sa.Column('notes', sa.Text(), nullable=True),
    sa.Column('status', sa.String(length=16), server_default='open', nullable=False),
    sa.Column('priority', sa.Integer(), server_default='0', nullable=False),
    sa.Column('due_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('remind_brief_id', sa.String(length=36), nullable=True),
    sa.Column('source', sa.String(length=16), server_default='dashboard', nullable=False),
    sa.Column('call_id', sa.String(length=36), nullable=True),
    sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_tasks_workspace_id'), 'tasks', ['workspace_id'], unique=False)
    op.create_index('ix_tasks_workspace_user_status', 'tasks', ['workspace_id', 'user_id', 'status'], unique=False)
    op.create_table('deferred_batches',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('user_id', sa.String(length=36), nullable=False),
    sa.Column('call_id', sa.String(length=36), nullable=True),
    sa.Column('status', sa.String(length=16), server_default='pending', nullable=False),
    sa.Column('instructions', sa.Text(), nullable=False),
    sa.Column('authorization_quotes', postgresql.JSONB(astext_type=sa.Text()), server_default='[]', nullable=False),
    sa.Column('plan', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('report', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('report_ready_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_deferred_batches_workspace_id'), 'deferred_batches', ['workspace_id'], unique=False)
    op.create_table('deferred_task_runs',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('batch_id', sa.String(length=36), nullable=False),
    sa.Column('step_no', sa.Integer(), nullable=False),
    sa.Column('title', sa.String(length=500), nullable=False),
    sa.Column('status', sa.String(length=16), server_default='pending', nullable=False),
    sa.Column('tool_calls', postgresql.JSONB(astext_type=sa.Text()), server_default='[]', nullable=False),
    sa.Column('result', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.ForeignKeyConstraint(['batch_id'], ['deferred_batches.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_deferred_task_runs_batch_id'), 'deferred_task_runs', ['batch_id'], unique=False)
    op.create_index(op.f('ix_deferred_task_runs_workspace_id'), 'deferred_task_runs', ['workspace_id'], unique=False)
    _post_upgrade()


def downgrade() -> None:
    for table in reversed(TABLES):
        op.drop_table(table)
    _post_downgrade()


# --------------------------------------------------------------------------- #
#  Hand-written steps
# --------------------------------------------------------------------------- #


def _pre_upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")


def _post_upgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'voxa_app') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE
              ON user_profile, pin_attempts, user_phones, notes, tasks, deferred_batches,
                 deferred_task_runs
              TO voxa_app;
            GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO voxa_app;
          END IF;
        END $$;
        """
    )


def _post_downgrade() -> None:
    pass
