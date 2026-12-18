"""0007: existing-table changes, child workspace_id, platform workspace

ARCHITECTURE §3.1 / §3.3:

* ``workspaces``: ``trust_level``, ``settings``, ``owner_user_id``; ``timezone``
  loses its implicit UTC (nullable, set at bootstrap).
* ``calls``: brief/attempt links, principal, PIN, call token hash, heartbeat,
  one-way finalise bookkeeping, SIP status, ``redacted``; two composite indexes.
* ``contacts``: ``timezone``, ``language``.
* ``phone_numbers``: routing, registration and shared-DID columns.
* ``campaigns``: ``kind``, ``brief_template``.
* ``campaign_contacts`` / ``vad_chunks``: ``workspace_id``, backfilled from the
  parent row.
* No server default on any ``workspace_id`` (A1, finding 2): ``_ensure_schema``
  added ``DEFAULT 'default'`` on databases where the column arrived late.

Data:

* ``default.trust_level = 'approved'`` (it is the admin's, claimed at §16.3).
* Workspace ``platform`` (owns the shared DID and the "Voxa info" agent).
* When ``SHARED_DID`` is set in the migrate environment, that number moves to
  ``platform`` with ``is_shared`` and ``routing_strategy='by_caller_id'``.

Revision ID: 0007
Revises: 0006
"""

import os
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0007"
down_revision: Union[str, Sequence[str], None] = "0006"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TENANT_TABLES = ("agents", "calls", "contacts", "phone_numbers", "campaigns", "vad_sessions")


def upgrade() -> None:
    # -- workspaces ------------------------------------------------------------
    op.add_column(
        "workspaces",
        sa.Column("trust_level", sa.String(length=16), server_default="sandbox", nullable=False),
    )
    op.add_column(
        "workspaces",
        sa.Column(
            "settings",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default="{}",
            nullable=False,
        ),
    )
    op.add_column("workspaces", sa.Column("owner_user_id", sa.String(length=36), nullable=True))
    op.alter_column(
        "workspaces", "timezone", existing_type=sa.VARCHAR(length=64), nullable=True
    )
    op.execute("ALTER TABLE workspaces ALTER COLUMN timezone DROP DEFAULT")
    op.create_index(
        op.f("ix_workspaces_owner_user_id"), "workspaces", ["owner_user_id"], unique=False
    )

    # -- calls -----------------------------------------------------------------
    op.add_column("calls", sa.Column("brief_id", sa.String(length=36), nullable=True))
    op.add_column("calls", sa.Column("attempt_id", sa.String(length=36), nullable=True))
    op.add_column(
        "calls",
        sa.Column("principal", sa.String(length=16), server_default="unknown", nullable=False),
    )
    op.add_column("calls", sa.Column("principal_user_id", sa.String(length=36), nullable=True))
    op.add_column("calls", sa.Column("pin_verified_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("calls", sa.Column("call_token_hash", sa.String(length=64), nullable=True))
    op.add_column(
        "calls", sa.Column("last_heartbeat_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "calls",
        sa.Column("final_source", sa.String(length=16), server_default="none", nullable=False),
    )
    op.add_column("calls", sa.Column("finalised_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "calls", sa.Column("analysis_rev", sa.Integer(), server_default="0", nullable=False)
    )
    op.add_column("calls", sa.Column("analysis_status", sa.String(length=16), nullable=True))
    op.add_column("calls", sa.Column("ended_reason", sa.String(length=64), nullable=True))
    op.add_column("calls", sa.Column("sip_status_code", sa.Integer(), nullable=True))
    op.add_column(
        "calls", sa.Column("redacted", sa.Boolean(), server_default="false", nullable=False)
    )
    op.create_index(op.f("ix_calls_brief_id"), "calls", ["brief_id"], unique=False)
    op.create_index(
        "ix_calls_phone_created", "calls", ["phone_number", "created_at"], unique=False
    )
    op.create_index(
        "ix_calls_workspace_created", "calls", ["workspace_id", "created_at"], unique=False
    )
    # Calls that already finished were finalised by the worker report.
    op.execute(
        "UPDATE calls SET final_source = 'reported', finalised_at = COALESCE(ended_at, updated_at) "
        "WHERE status IN ('completed', 'failed', 'no_answer', 'busy', 'canceled', 'transferred')"
    )

    # -- contacts / phone_numbers / campaigns ----------------------------------
    op.add_column("contacts", sa.Column("timezone", sa.String(length=64), nullable=True))
    op.add_column("contacts", sa.Column("language", sa.String(length=16), nullable=True))

    op.add_column(
        "phone_numbers",
        sa.Column(
            "routing_strategy", sa.String(length=24), server_default="fixed_agent", nullable=False
        ),
    )
    op.add_column(
        "phone_numbers",
        sa.Column(
            "unknown_caller_policy", sa.String(length=16), server_default="reject", nullable=False
        ),
    )
    op.add_column(
        "phone_numbers", sa.Column("fallback_agent_id", sa.String(length=36), nullable=True)
    )
    op.add_column(
        "phone_numbers", sa.Column("outbound_trunk_id", sa.String(length=64), nullable=True)
    )
    op.add_column(
        "phone_numbers", sa.Column("registered_at", sa.DateTime(timezone=True), nullable=True)
    )
    op.add_column(
        "phone_numbers", sa.Column("registration_ref", sa.String(length=255), nullable=True)
    )
    op.add_column(
        "phone_numbers",
        sa.Column("is_shared", sa.Boolean(), server_default="false", nullable=False),
    )

    op.add_column(
        "campaigns",
        sa.Column("kind", sa.String(length=16), server_default="campaign", nullable=False),
    )
    op.add_column(
        "campaigns",
        sa.Column("brief_template", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )

    # -- child workspace_id, backfilled from the parent ------------------------
    op.add_column("campaign_contacts", sa.Column("workspace_id", sa.String(length=36)))
    op.execute(
        "UPDATE campaign_contacts cc SET workspace_id = c.workspace_id "
        "FROM campaigns c WHERE c.id = cc.campaign_id AND cc.workspace_id IS NULL"
    )
    op.alter_column("campaign_contacts", "workspace_id", nullable=False)
    op.create_index(
        op.f("ix_campaign_contacts_workspace_id"),
        "campaign_contacts",
        ["workspace_id"],
        unique=False,
    )

    op.add_column("vad_chunks", sa.Column("workspace_id", sa.String(length=36)))
    op.execute(
        "UPDATE vad_chunks v SET workspace_id = c.workspace_id "
        "FROM calls c WHERE c.id = v.call_id AND v.workspace_id IS NULL"
    )
    op.alter_column("vad_chunks", "workspace_id", nullable=False)
    op.create_index(
        op.f("ix_vad_chunks_workspace_id"), "vad_chunks", ["workspace_id"], unique=False
    )

    # -- no default workspace, anywhere ----------------------------------------
    for table in _TENANT_TABLES:
        op.execute(f'ALTER TABLE "{table}" ALTER COLUMN workspace_id DROP DEFAULT')

    # -- data --------------------------------------------------------------------
    op.execute("UPDATE workspaces SET trust_level = 'approved' WHERE id = 'default'")
    op.execute(
        """
        INSERT INTO workspaces (id, name, industry, api_key_hint, trust_level, settings,
            rate_per_minute_usd, max_concurrent_calls, is_active, notes, created_at, updated_at)
        VALUES ('platform', 'Voxa platform', '', '', 'approved', '{}', 0, 5, TRUE,
            'Owns the shared DID and the Voxa info agent.', now(), now())
        ON CONFLICT (id) DO NOTHING
        """
    )
    shared_did = (os.environ.get("SHARED_DID") or "").strip()
    if shared_did:
        op.execute(
            sa.text(
                "UPDATE phone_numbers SET workspace_id = 'platform', is_shared = TRUE, "
                "routing_strategy = 'by_caller_id' WHERE e164 = :e164"
            ).bindparams(e164=shared_did)
        )


def downgrade() -> None:
    op.execute(
        "UPDATE phone_numbers SET workspace_id = 'default' WHERE workspace_id = 'platform'"
    )
    op.execute("DELETE FROM workspaces WHERE id = 'platform'")
    op.drop_index(op.f("ix_vad_chunks_workspace_id"), table_name="vad_chunks")
    op.drop_column("vad_chunks", "workspace_id")
    op.drop_index(op.f("ix_campaign_contacts_workspace_id"), table_name="campaign_contacts")
    op.drop_column("campaign_contacts", "workspace_id")
    for column in ("brief_template", "kind"):
        op.drop_column("campaigns", column)
    for column in (
        "is_shared",
        "registration_ref",
        "registered_at",
        "outbound_trunk_id",
        "fallback_agent_id",
        "unknown_caller_policy",
        "routing_strategy",
    ):
        op.drop_column("phone_numbers", column)
    for column in ("language", "timezone"):
        op.drop_column("contacts", column)
    op.drop_index("ix_calls_workspace_created", table_name="calls")
    op.drop_index("ix_calls_phone_created", table_name="calls")
    op.drop_index(op.f("ix_calls_brief_id"), table_name="calls")
    for column in (
        "redacted",
        "sip_status_code",
        "ended_reason",
        "analysis_status",
        "analysis_rev",
        "finalised_at",
        "final_source",
        "last_heartbeat_at",
        "call_token_hash",
        "pin_verified_at",
        "principal_user_id",
        "principal",
        "attempt_id",
        "brief_id",
    ):
        op.drop_column("calls", column)
    op.drop_index(op.f("ix_workspaces_owner_user_id"), table_name="workspaces")
    op.execute("UPDATE workspaces SET timezone = 'UTC' WHERE timezone IS NULL")
    op.alter_column("workspaces", "timezone", nullable=False)
    for column in ("owner_user_id", "settings", "trust_level"):
        op.drop_column("workspaces", column)
