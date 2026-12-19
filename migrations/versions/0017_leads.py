"""0017: leads, score history, follow-up runs, lead policies

ARCHITECTURE §3.3, §11.2 B3 and B4. ``call_briefs.lead_id`` becomes a foreign key,
and every contact a business agent has talked to becomes a lead, unscored.

Revision ID: 0017
Revises: 0016
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0017"
down_revision: Union[str, Sequence[str], None] = "0016"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: Created by this revision, in dependency order.
TABLES = ["leads", "lead_score_history", "followup_runs", "lead_policies"]


def upgrade() -> None:
    op.create_table('leads',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('contact_id', sa.String(length=36), nullable=False),
    sa.Column('agent_id', sa.String(length=36), nullable=True),
    sa.Column('assigned_user_id', sa.String(length=36), nullable=True),
    sa.Column('is_demo', sa.Boolean(), server_default='false', nullable=False),
    sa.Column('stage', sa.String(length=16), server_default='new', nullable=False),
    sa.Column('source', sa.String(length=32), server_default='call', nullable=False),
    sa.Column('tags', postgresql.JSONB(astext_type=sa.Text()), server_default='[]', nullable=False),
    sa.Column('notes', sa.Text(), server_default='', nullable=False),
    sa.Column('lost_reason', sa.String(length=255), nullable=True),
    sa.Column('closed_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('score', sa.Integer(), nullable=True),
    sa.Column('temperature', sa.String(length=8), nullable=True),
    sa.Column('why', sa.Text(), nullable=True),
    sa.Column('next_action', sa.Text(), nullable=True),
    sa.Column('signals', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.Column('scored_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('last_call_id', sa.String(length=36), nullable=True),
    sa.Column('last_interaction_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('interactions', sa.Integer(), server_default='0', nullable=False),
    sa.Column('no_answer_streak', sa.Integer(), server_default='0', nullable=False),
    sa.Column('followup_state', sa.String(length=16), server_default='active', nullable=False),
    sa.Column('followup_step', sa.Integer(), server_default='0', nullable=False),
    sa.Column('next_followup_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('auto_recalls_total', sa.Integer(), server_default='0', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.CheckConstraint('score BETWEEN 0 AND 100', name='ck_lead_score'),
    sa.ForeignKeyConstraint(['agent_id'], ['agents.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['contact_id'], ['contacts.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('workspace_id', 'contact_id', 'is_demo', name='uq_lead_contact')
    )
    op.create_index(op.f('ix_leads_agent_id'), 'leads', ['agent_id'], unique=False)
    op.create_index('ix_leads_board', 'leads', ['workspace_id', 'stage', 'score'], unique=False)
    op.create_index('ix_leads_contact', 'leads', ['contact_id'], unique=False)
    op.create_index('ix_leads_followup_due', 'leads', ['next_followup_at'], unique=False, postgresql_where=sa.text("followup_state = 'active' AND next_followup_at IS NOT NULL"))
    op.create_index('ix_leads_recent', 'leads', ['workspace_id', 'last_interaction_at'], unique=False)
    op.create_index(op.f('ix_leads_workspace_id'), 'leads', ['workspace_id'], unique=False)
    op.create_table('lead_score_history',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
    sa.Column('lead_id', sa.String(length=36), nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('call_id', sa.String(length=36), nullable=True),
    sa.Column('analysis_rev', sa.Integer(), nullable=True),
    sa.Column('score', sa.Integer(), nullable=False),
    sa.Column('previous_score', sa.Integer(), nullable=True),
    sa.Column('temperature', sa.String(length=8), nullable=False),
    sa.Column('why', sa.Text(), nullable=False),
    sa.Column('next_action', sa.Text(), nullable=True),
    sa.Column('signals', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.Column('breakdown', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.ForeignKeyConstraint(['lead_id'], ['leads.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('lead_id', 'call_id', 'analysis_rev', name='uq_lead_score_call')
    )
    op.create_index(op.f('ix_lead_score_history_workspace_id'), 'lead_score_history', ['workspace_id'], unique=False)
    op.create_index('ix_lead_scores_lead', 'lead_score_history', ['workspace_id', 'lead_id', 'id'], unique=False)
    op.create_table('followup_runs',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('lead_id', sa.String(length=36), nullable=False),
    sa.Column('rule', sa.String(length=32), nullable=False),
    sa.Column('step', sa.Integer(), nullable=False),
    sa.Column('status', sa.String(length=16), server_default='scheduled', nullable=False),
    sa.Column('brief_id', sa.String(length=36), nullable=True),
    sa.Column('due_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('reason', sa.String(length=255), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.ForeignKeyConstraint(['brief_id'], ['call_briefs.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['lead_id'], ['leads.id'], ondelete='CASCADE'),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('lead_id', 'rule', 'step', name='uq_followup_step')
    )
    op.create_index(op.f('ix_followup_runs_brief_id'), 'followup_runs', ['brief_id'], unique=False)
    op.create_index(op.f('ix_followup_runs_workspace_id'), 'followup_runs', ['workspace_id'], unique=False)
    op.create_index('ix_followups_workspace_status', 'followup_runs', ['workspace_id', 'status'], unique=False)
    op.create_table('lead_policies',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('scoring', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.Column('followup', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('workspace_id', name='uq_lead_policy_workspace')
    )
    op.create_index(op.f('ix_lead_policies_workspace_id'), 'lead_policies', ['workspace_id'], unique=False)
    _post_upgrade()


def downgrade() -> None:
    op.drop_constraint("call_briefs_lead_id_fkey", "call_briefs", type_="foreignkey")
    op.execute("UPDATE call_briefs SET lead_id = NULL WHERE lead_id IS NOT NULL")
    for table in reversed(TABLES):
        op.drop_table(table)


# --------------------------------------------------------------------------- #
#  Hand-written steps
# --------------------------------------------------------------------------- #


def _post_upgrade() -> None:
    # Nothing could have written one before this table existed.
    op.execute(
        "UPDATE call_briefs SET lead_id = NULL "
        "WHERE lead_id IS NOT NULL AND lead_id NOT IN (SELECT id FROM leads)"
    )
    op.create_foreign_key(
        "call_briefs_lead_id_fkey", "call_briefs", "leads", ["lead_id"], ["id"], ondelete="SET NULL"
    )
    op.execute(_BACKFILL)
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'voxa_app') THEN
            GRANT SELECT, INSERT, UPDATE, DELETE
              ON leads, lead_score_history, followup_runs, lead_policies
              TO voxa_app;
            GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO voxa_app;
          END IF;
        END $$;
        """
    )


#: One lead per contact a business agent has spoken with or tried to. Left out: calls
#: of a personal assistant, calls with the owner, calls erased on request, the
#: workspace's own phones, and the platform's workspace.
_BACKFILL = """
WITH talked AS (
    SELECT c.workspace_id, c.contact_id,
           count(*) AS calls,
           max(COALESCE(c.ended_at, c.started_at, c.created_at)) AS last_at,
           (array_agg(c.id ORDER BY COALESCE(c.ended_at, c.started_at, c.created_at) DESC, c.id))[1]
               AS last_call_id,
           (array_agg(c.agent_id ORDER BY COALESCE(c.ended_at, c.started_at, c.created_at) DESC, c.id))[1]
               AS agent_id
    FROM calls c
    WHERE c.contact_id IS NOT NULL
      AND c.workspace_id <> 'platform'
      AND c.status NOT IN ('scheduled', 'queued')
      AND c.principal <> 'user'
      AND NOT c.redacted
      AND NOT EXISTS (
          SELECT 1 FROM user_profile p
          WHERE p.workspace_id = c.workspace_id AND p.personal_agent_id = c.agent_id
      )
    GROUP BY c.workspace_id, c.contact_id
)
INSERT INTO leads (
    id, workspace_id, contact_id, agent_id, stage, source, last_call_id, last_interaction_at,
    interactions, followup_state, closed_at, created_at, updated_at
)
SELECT gen_random_uuid()::text, k.workspace_id, k.id, a.id,
       CASE WHEN k.stage IN ('new', 'contacted', 'qualified', 'booked', 'won', 'lost') THEN k.stage
            WHEN k.stage = 'do_not_call' THEN 'lost'
            ELSE 'contacted' END,
       'migration', t.last_call_id, t.last_at, t.calls,
       -- Nobody asked for these people to be called again.
       CASE WHEN k.do_not_call OR k.stage IN ('booked', 'won', 'lost', 'do_not_call')
            THEN 'stopped' ELSE 'parked' END,
       CASE WHEN k.stage IN ('won', 'lost', 'do_not_call') THEN t.last_at END,
       k.created_at, now()
FROM talked t
JOIN contacts k ON k.id = t.contact_id AND k.workspace_id = t.workspace_id
LEFT JOIN agents a ON a.id = t.agent_id AND a.workspace_id = t.workspace_id
WHERE NOT EXISTS (
    SELECT 1 FROM user_phones u
    WHERE u.workspace_id = k.workspace_id AND u.e164 = k.phone_number AND u.verified_at IS NOT NULL
)
ON CONFLICT DO NOTHING
"""
