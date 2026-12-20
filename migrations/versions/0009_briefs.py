"""0009: call briefs and attempts

ARCHITECTURE §3.2 / §3.3. Generated from the models with ``alembic
revision --autogenerate`` and edited; data steps are hand-written below.

Backfill (finding 18): scheduled calls and queued campaign contacts become
**draft** briefs - inert until the owner reviews and schedules them. The legacy
rows are left untouched (nothing dispatched scheduled calls anyway, D6).
Provenance is the idempotency key: ``migrate:call:<id>`` /
``migrate:campaign_contact:<id>``, so the backfill is re-runnable.

Revision ID: 0009
Revises: 0008
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "0009"
down_revision: Union[str, Sequence[str], None] = "0008"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: Created by this revision, in dependency order.
TABLES = ['call_briefs', 'brief_attempts']


def upgrade() -> None:
    _pre_upgrade()
    op.create_table('call_briefs',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('user_id', sa.String(length=36), nullable=True),
    sa.Column('created_by', sa.String(length=32), server_default='user', nullable=False),
    sa.Column('kind', sa.String(length=24), nullable=False),
    sa.Column('preset', sa.String(length=32), nullable=True),
    sa.Column('status', sa.String(length=16), server_default='draft', nullable=False),
    sa.Column('paused_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('requested_purpose', sa.String(length=16), nullable=True),
    sa.Column('self_demo', sa.Boolean(), server_default='false', nullable=False),
    sa.Column('is_series', sa.Boolean(), server_default='false', nullable=False),
    sa.Column('parent_brief_id', sa.String(length=36), nullable=True),
    sa.Column('root_brief_id', sa.String(length=36), nullable=True),
    sa.Column('campaign_id', sa.String(length=36), nullable=True),
    sa.Column('agent_id', sa.String(length=36), nullable=True),
    sa.Column('contact_id', sa.String(length=36), nullable=True),
    sa.Column('lead_id', sa.String(length=36), nullable=True),
    sa.Column('target_phone', sa.String(length=32), nullable=False),
    sa.Column('target_name', sa.String(length=160), nullable=True),
    sa.Column('target_language', sa.String(length=16), nullable=True),
    sa.Column('target_timezone', sa.String(length=64), nullable=True),
    sa.Column('spec', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.Column('run_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('next_attempt_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('tz', sa.String(length=64), nullable=True),
    sa.Column('recurrence', sa.Text(), nullable=True),
    sa.Column('expires_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('retry_max', sa.Integer(), server_default='2', nullable=False),
    sa.Column('attempts_made', sa.Integer(), server_default='0', nullable=False),
    sa.Column('idempotency_key', sa.String(length=255), nullable=True),
    sa.Column('spec_hash', sa.String(length=64), nullable=True),
    sa.Column('result', postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    sa.Column('outcome', sa.String(length=32), nullable=True),
    sa.Column('failure_reason', sa.String(length=64), nullable=True),
    sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('cancelled_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('version', sa.Integer(), server_default='1', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.ForeignKeyConstraint(['agent_id'], ['agents.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['campaign_id'], ['campaigns.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('workspace_id', 'idempotency_key', name='uq_brief_idempotency')
    )
    op.create_index('ix_briefs_claim', 'call_briefs', ['next_attempt_at', 'workspace_id'], unique=False, postgresql_where=sa.text("status = 'scheduled' AND paused_at IS NULL AND NOT is_series"))
    op.create_index('ix_briefs_target_phone', 'call_briefs', ['target_phone'], unique=False)
    op.create_index('ix_briefs_workspace_status', 'call_briefs', ['workspace_id', 'status'], unique=False)
    op.create_index(op.f('ix_call_briefs_campaign_id'), 'call_briefs', ['campaign_id'], unique=False)
    op.create_index(op.f('ix_call_briefs_contact_id'), 'call_briefs', ['contact_id'], unique=False)
    op.create_index(op.f('ix_call_briefs_lead_id'), 'call_briefs', ['lead_id'], unique=False)
    op.create_index(op.f('ix_call_briefs_parent_brief_id'), 'call_briefs', ['parent_brief_id'], unique=False)
    op.create_index(op.f('ix_call_briefs_user_id'), 'call_briefs', ['user_id'], unique=False)
    op.create_index(op.f('ix_call_briefs_workspace_id'), 'call_briefs', ['workspace_id'], unique=False)
    op.create_table('brief_attempts',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('kind', sa.String(length=16), server_default='brief', nullable=False),
    sa.Column('brief_id', sa.String(length=36), nullable=True),
    sa.Column('attempt_no', sa.Integer(), nullable=False),
    sa.Column('call_id', sa.String(length=36), nullable=True),
    sa.Column('effective_purpose', sa.String(length=16), nullable=True),
    sa.Column('state', sa.String(length=16), server_default='claimed', nullable=False),
    sa.Column('lease_owner', sa.String(length=64), nullable=True),
    sa.Column('lease_until', sa.DateTime(timezone=True), nullable=True),
    sa.Column('permit_nonce', sa.String(length=64), nullable=True),
    sa.Column('permit_used_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('dispatch_id', sa.String(length=128), nullable=True),
    sa.Column('sip_requested_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('sip_call_id', sa.String(length=128), nullable=True),
    sa.Column('answered_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('ended_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('call_status', sa.String(length=24), nullable=True),
    sa.Column('sip_status_code', sa.Integer(), nullable=True),
    sa.Column('audit_id', sa.BigInteger(), nullable=True),
    sa.Column('error', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.CheckConstraint("(kind = 'brief' AND brief_id IS NOT NULL) OR (kind = 'verification' AND brief_id IS NULL)", name='ck_attempt_kind_brief'),
    sa.ForeignKeyConstraint(['brief_id'], ['call_briefs.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['call_id'], ['calls.id'], ),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('brief_id', 'attempt_no', name='uq_attempt_brief_no'),
    sa.UniqueConstraint('call_id')
    )
    op.create_index('ix_attempts_lease', 'brief_attempts', ['lease_until'], unique=False)
    op.create_index('ix_attempts_workspace_state', 'brief_attempts', ['workspace_id', 'state'], unique=False)
    op.create_index(op.f('ix_brief_attempts_workspace_id'), 'brief_attempts', ['workspace_id'], unique=False)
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
    # Prompt variables become brief facts (string values only, as BriefContext
    # requires). Old rows may hold JSON null or [] instead of an object, which
    # json_each rejects; null values inside an object carry no fact.
    facts = (
        "COALESCE((SELECT jsonb_object_agg(key, value #>> '{{}}') "
        "FROM json_each(CASE WHEN json_typeof({col}) = 'object' THEN {col} "
        "ELSE '{{}}'::json END) WHERE json_typeof(value) <> 'null'), '{{}}'::jsonb)"
    )
    op.execute(
        f"""
        INSERT INTO call_briefs
            (id, workspace_id, user_id, created_by, kind, status, self_demo, is_series,
             agent_id, contact_id, campaign_id, target_phone, spec, run_at, tz,
             retry_max, attempts_made, idempotency_key, version, created_at, updated_at)
        SELECT gen_random_uuid()::text, c.workspace_id, NULL, 'system:migration',
               'scheduled_intent', 'draft', FALSE, FALSE,
               c.agent_id, c.contact_id, c.campaign_id, c.phone_number,
               jsonb_build_object(
                   'kind', 'scheduled_intent',
                   'target', jsonb_build_object('phone', c.phone_number),
                   'agent_id', c.agent_id,
                   'campaign_id', c.campaign_id,
                   'objective', 'Scheduled call migrated from the legacy scheduler. '
                                || 'Review and schedule it.',
                   'context', jsonb_build_object('facts', {facts.format(col="c.variables")}),
                   'schedule', jsonb_build_object(
                       'run_at', c.scheduled_at,
                       'timezone', COALESCE(w.timezone, 'Asia/Kolkata'))),
               c.scheduled_at, COALESCE(w.timezone, 'Asia/Kolkata'),
               2, 0, 'migrate:call:' || c.id, 1, now(), now()
        FROM calls c
        JOIN workspaces w ON w.id = c.workspace_id
        WHERE c.status = 'scheduled' AND c.phone_number IS NOT NULL
        ON CONFLICT ON CONSTRAINT uq_brief_idempotency DO NOTHING
        """
    )
    op.execute(
        f"""
        INSERT INTO call_briefs
            (id, workspace_id, user_id, created_by, kind, status, self_demo, is_series,
             agent_id, contact_id, campaign_id, target_phone, target_name, spec, tz,
             retry_max, attempts_made, idempotency_key, version, created_at, updated_at)
        SELECT gen_random_uuid()::text, cc.workspace_id, NULL, 'system:migration',
               'campaign', 'draft', FALSE, FALSE,
               k.agent_id, cc.contact_id, k.id, cc.phone_number, cc.name,
               jsonb_build_object(
                   'kind', 'campaign',
                   'target', jsonb_build_object('phone', cc.phone_number, 'name', cc.name),
                   'agent_id', k.agent_id,
                   'campaign_id', k.id,
                   'objective', 'Campaign call migrated from the legacy dial list. '
                                || 'Review and schedule it.',
                   'context', jsonb_build_object('facts', {facts.format(col="cc.variables")}),
                   'schedule', jsonb_build_object(
                       'timezone', COALESCE(w.timezone, 'Asia/Kolkata'))),
               COALESCE(w.timezone, 'Asia/Kolkata'),
               k.max_attempts, 0, 'migrate:campaign_contact:' || cc.id, 1, now(), now()
        FROM campaign_contacts cc
        JOIN campaigns k ON k.id = cc.campaign_id
        JOIN workspaces w ON w.id = cc.workspace_id
        WHERE cc.status = 'queued'
        ON CONFLICT ON CONSTRAINT uq_brief_idempotency DO NOTHING
        """
    )


def _post_downgrade() -> None:
    pass
