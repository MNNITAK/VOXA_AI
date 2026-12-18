"""0012: connectors

ARCHITECTURE §3.2 / §3.3. Generated from the models with ``alembic
revision --autogenerate`` and edited; data steps are hand-written below.

``tool_audit`` is append-only for ``voxa_app`` (INSERT, SELECT), like 0010's audits.

Revision ID: 0012
Revises: 0011
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "0012"
down_revision: Union[str, Sequence[str], None] = "0011"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: Created by this revision, in dependency order.
TABLES = ['connector_accounts', 'oauth_states', 'tool_policies', 'pending_confirmations', 'tool_audit']


def upgrade() -> None:
    _pre_upgrade()
    op.create_table('connector_accounts',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('user_id', sa.String(length=36), nullable=False),
    sa.Column('connector_id', sa.String(length=48), nullable=False),
    sa.Column('status', sa.String(length=16), server_default='connected', nullable=False),
    sa.Column('auth_kind', sa.String(length=16), nullable=False),
    sa.Column('ciphertext', sa.Text(), nullable=True),
    sa.Column('scopes', postgresql.JSONB(astext_type=sa.Text()), server_default='[]', nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('account_label', sa.String(length=160), server_default='default', nullable=False),
    sa.Column('external_account_id', sa.String(length=255), nullable=True),
    sa.Column('settings', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.Column('last_ok_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_error_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_error', sa.Text(), nullable=True),
    sa.Column('error_count', sa.Integer(), server_default='0', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('workspace_id', 'connector_id', 'account_label', name='uq_connector_account_label')
    )
    op.create_index(op.f('ix_connector_accounts_user_id'), 'connector_accounts', ['user_id'], unique=False)
    op.create_index(op.f('ix_connector_accounts_workspace_id'), 'connector_accounts', ['workspace_id'], unique=False)
    op.create_table('oauth_states',
    sa.Column('state', sa.String(length=128), nullable=False),
    sa.Column('user_id', sa.String(length=36), nullable=False),
    sa.Column('connector_id', sa.String(length=48), nullable=False),
    sa.Column('code_verifier', sa.String(length=128), nullable=True),
    sa.Column('cookie_nonce_hash', sa.String(length=64), nullable=False),
    sa.Column('redirect_to', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('consumed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.PrimaryKeyConstraint('state')
    )
    op.create_index(op.f('ix_oauth_states_workspace_id'), 'oauth_states', ['workspace_id'], unique=False)
    op.create_table('tool_policies',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('user_id', sa.String(length=36), nullable=True),
    sa.Column('connector_id', sa.String(length=48), nullable=False),
    sa.Column('tool_name', sa.String(length=64), server_default='*', nullable=False),
    sa.Column('tier', sa.String(length=16), nullable=False),
    sa.Column('mode', sa.String(length=8), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.CheckConstraint("NOT (tier = 'money' AND mode = 'auto')", name='ck_tool_policy_money'),
    sa.CheckConstraint("mode IN ('never', 'auto', 'confirm')", name='ck_tool_policy_mode'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('workspace_id', 'connector_id', 'tool_name', name='uq_tool_policy')
    )
    op.create_index(op.f('ix_tool_policies_workspace_id'), 'tool_policies', ['workspace_id'], unique=False)
    op.create_table('pending_confirmations',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('call_id', sa.String(length=36), nullable=True),
    sa.Column('run_id', sa.String(length=36), nullable=True),
    sa.Column('connector_id', sa.String(length=48), nullable=False),
    sa.Column('tool_name', sa.String(length=64), nullable=False),
    sa.Column('args_hash', sa.String(length=64), nullable=False),
    sa.Column('readback', sa.Text(), nullable=False),
    sa.Column('token_hash', sa.String(length=64), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('confirmed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('consumed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_pending_confirmations_call_id'), 'pending_confirmations', ['call_id'], unique=False)
    op.create_index(op.f('ix_pending_confirmations_workspace_id'), 'pending_confirmations', ['workspace_id'], unique=False)
    op.create_table('tool_audit',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
    sa.Column('occurred_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('user_id', sa.String(length=36), nullable=True),
    sa.Column('call_id', sa.String(length=36), nullable=True),
    sa.Column('run_id', sa.String(length=36), nullable=True),
    sa.Column('connector_id', sa.String(length=48), nullable=False),
    sa.Column('tool_name', sa.String(length=64), nullable=False),
    sa.Column('tier', sa.String(length=16), nullable=False),
    sa.Column('principal', sa.String(length=16), nullable=True),
    sa.Column('decision', sa.String(length=24), nullable=False),
    sa.Column('reason', sa.Text(), nullable=True),
    sa.Column('args_redacted', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.Column('result_summary', sa.Text(), nullable=True),
    sa.Column('latency_ms', sa.Integer(), nullable=True),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_tool_audit_workspace_id'), 'tool_audit', ['workspace_id'], unique=False)
    op.create_index('ix_tool_audit_workspace_occurred', 'tool_audit', ['workspace_id', 'occurred_at'], unique=False)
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
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'voxa_app') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE
              ON connector_accounts, oauth_states, tool_policies, pending_confirmations
              TO voxa_app;
            GRANT SELECT, INSERT ON tool_audit TO voxa_app;
            GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO voxa_app;
            -- voxa_owner's default privileges (0010) include them.
            REVOKE UPDATE, DELETE, TRUNCATE ON tool_audit FROM voxa_app;
          END IF;
        END $$;
        """
    )


def _post_downgrade() -> None:
    pass
