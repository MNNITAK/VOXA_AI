"""0010: compliance tables and DB role grants

ARCHITECTURE §3.2 / §3.3. Generated from the models with ``alembic
revision --autogenerate`` and edited; data steps are hand-written below.

Backfill: ``contacts.do_not_call`` -> workspace ``dnc_entries`` (source
``manual``). Grants: when the ``voxa_app`` role exists it gets DML only, and
``compliance_audit`` / ``consent_records`` are append-only (INSERT, SELECT).
Later revisions grant on their own new tables only: a blanket re-grant would
reopen UPDATE/DELETE on the audit tables.

Revision ID: 0010
Revises: 0009
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql


revision: str = "0010"
down_revision: Union[str, Sequence[str], None] = "0009"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: Created by this revision, in dependency order.
TABLES = ['compliance_audit', 'platform_dnc', 'dnc_entries', 'dnd_registry', 'consent_records']


def upgrade() -> None:
    _pre_upgrade()
    op.create_table('compliance_audit',
    sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
    sa.Column('occurred_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('brief_id', sa.String(length=36), nullable=True),
    sa.Column('attempt_id', sa.String(length=36), nullable=True),
    sa.Column('call_id', sa.String(length=36), nullable=True),
    sa.Column('phone', sa.String(length=32), nullable=False),
    sa.Column('purpose', sa.String(length=16), nullable=True),
    sa.Column('kind', sa.String(length=16), nullable=False),
    sa.Column('verdict', sa.String(length=8), nullable=False),
    sa.Column('exempt', sa.Boolean(), server_default='false', nullable=False),
    sa.Column('reason_codes', sa.ARRAY(sa.String(length=48)), server_default='{}', nullable=False),
    sa.Column('checks', postgresql.JSONB(astext_type=sa.Text()), server_default='[]', nullable=False),
    sa.Column('actor', sa.String(length=80), nullable=False),
    sa.Column('gate_version', sa.String(length=32), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_audit_phone_occurred', 'compliance_audit', ['phone', 'occurred_at'], unique=False)
    op.create_index('ix_audit_workspace_occurred', 'compliance_audit', ['workspace_id', 'occurred_at'], unique=False)
    op.create_index(op.f('ix_compliance_audit_brief_id'), 'compliance_audit', ['brief_id'], unique=False)
    op.create_index(op.f('ix_compliance_audit_call_id'), 'compliance_audit', ['call_id'], unique=False)
    op.create_index(op.f('ix_compliance_audit_workspace_id'), 'compliance_audit', ['workspace_id'], unique=False)
    op.create_table('platform_dnc',
    sa.Column('phone', sa.String(length=32), nullable=False),
    sa.Column('source', sa.String(length=24), nullable=False),
    sa.Column('call_id', sa.String(length=36), nullable=True),
    sa.Column('workspace_id_origin', sa.String(length=36), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('cleared_at', sa.DateTime(timezone=True), nullable=True),
    sa.Column('cleared_reason', sa.Text(), nullable=True),
    sa.PrimaryKeyConstraint('phone')
    )
    op.create_table('dnc_entries',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('phone', sa.String(length=32), nullable=False),
    sa.Column('source', sa.String(length=24), nullable=False),
    sa.Column('reason', sa.Text(), nullable=True),
    sa.Column('call_id', sa.String(length=36), nullable=True),
    sa.Column('created_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.PrimaryKeyConstraint('id'),
    sa.UniqueConstraint('workspace_id', 'phone', name='uq_dnc_workspace_phone')
    )
    op.create_index(op.f('ix_dnc_entries_workspace_id'), 'dnc_entries', ['workspace_id'], unique=False)
    op.create_table('dnd_registry',
    sa.Column('phone', sa.String(length=32), nullable=False),
    sa.Column('preference', sa.String(length=64), nullable=False),
    sa.Column('source', sa.String(length=64), nullable=False),
    sa.Column('imported_at', sa.DateTime(timezone=True), nullable=False),
    sa.PrimaryKeyConstraint('phone')
    )
    op.create_table('consent_records',
    sa.Column('id', sa.String(length=36), nullable=False),
    sa.Column('phone', sa.String(length=32), nullable=False),
    sa.Column('contact_id', sa.String(length=36), nullable=True),
    sa.Column('kind', sa.String(length=24), nullable=False),
    sa.Column('status', sa.String(length=16), nullable=False),
    sa.Column('method', sa.String(length=32), nullable=True),
    sa.Column('evidence', postgresql.JSONB(astext_type=sa.Text()), server_default='{}', nullable=False),
    sa.Column('recorded_at', sa.DateTime(timezone=True), nullable=False),
    sa.Column('workspace_id', sa.String(length=36), nullable=False),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index(op.f('ix_consent_records_workspace_id'), 'consent_records', ['workspace_id'], unique=False)
    op.create_index('ix_consent_workspace_phone', 'consent_records', ['workspace_id', 'phone', 'kind'], unique=False)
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
        INSERT INTO dnc_entries (id, workspace_id, phone, source, reason, created_at, updated_at)
        SELECT gen_random_uuid()::text, workspace_id, phone_number, 'manual',
               'migrated from contacts.do_not_call', now(), now()
        FROM contacts
        WHERE do_not_call
        ON CONFLICT ON CONSTRAINT uq_dnc_workspace_phone DO NOTHING
        """
    )

    # Runtime role (voxa_app): DML only, no DDL; audit tables append-only.
    # Conditional so development and CI databases without the roles still
    # migrate; production creates both roles first (§16.3 step 4).
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'voxa_app') THEN
            GRANT USAGE ON SCHEMA public TO voxa_app;
            REVOKE CREATE ON SCHEMA public FROM voxa_app;
            GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO voxa_app;
            GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO voxa_app;
            IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'voxa_owner') THEN
              ALTER DEFAULT PRIVILEGES FOR ROLE voxa_owner IN SCHEMA public
                GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO voxa_app;
              ALTER DEFAULT PRIVILEGES FOR ROLE voxa_owner IN SCHEMA public
                GRANT USAGE, SELECT ON SEQUENCES TO voxa_app;
            END IF;
            REVOKE UPDATE, DELETE, TRUNCATE ON compliance_audit, consent_records FROM voxa_app;
            -- The boot gate reads the revision; only voxa_owner moves it.
            REVOKE INSERT, UPDATE, DELETE ON alembic_version FROM voxa_app;
          END IF;
        END $$;
        """
    )


def _post_downgrade() -> None:
    pass
