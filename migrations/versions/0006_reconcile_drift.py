"""0006: reconcile create_all drift; Alembic becomes authoritative

Until now the schema was built by ``Base.metadata.create_all`` plus the additive
``_ensure_schema`` pass at boot, and the five earlier revisions were only ever
*stamped*. The two routes disagree in a handful of places (measured by
building both on Postgres 16 and diffing ``information_schema``/``pg_indexes``):

* ``vad_sessions`` / ``vad_chunks``: the revisions created most columns
  nullable; the models (and therefore every create_all-built database) have
  them ``NOT NULL``.
* ``vad_sessions.call_id``: the revisions made a ``UNIQUE`` *constraint* plus a
  plain index; create_all made a single unique index ``ix_vad_sessions_call_id``.
* ``ix_vad_sessions_agent_id`` only exists on create_all-built databases.
* ``ix_workspaces_clerk_org_id`` may be non-unique on databases where
  ``_ensure_schema`` created it before it became unique (the IF NOT EXISTS
  guard then skipped the unique version).
* The ``default`` workspace was seeded by ``init_db`` and never by a revision.

Every statement here is idempotent so it converges both kinds of database to
the model definition. Run it on production only after the stamp-and-verify
procedure in docs/ARCHITECTURE.md §16.3.

Revision ID: 0006
Revises: d8b1c05e7742
"""

from typing import Sequence, Union

from alembic import op

revision: str = "0006"
down_revision: Union[str, Sequence[str], None] = "d8b1c05e7742"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

#: (table, column, backfill literal) for columns the models declare NOT NULL.
_NOT_NULL = [
    ("vad_sessions", "format_version", "1"),
    ("vad_sessions", "algorithm", "''"),
    ("vad_sessions", "config_version", "0"),
    ("vad_sessions", "config", "'{}'::json"),
    ("vad_sessions", "frame_ms", "20.0"),
    ("vad_sessions", "frame_count", "0"),
    ("vad_sessions", "started_epoch", "0"),
    ("vad_sessions", "dropped_chunks", "0"),
    ("vad_sessions", "summary", "'{}'::json"),
    ("vad_sessions", "issues", "'[]'::json"),
    ("vad_sessions", "created_at", "now()"),
    ("vad_sessions", "updated_at", "now()"),
    ("vad_chunks", "frame_ms", "20.0"),
    ("vad_chunks", "codec", "'zlib-columnar-v1'"),
]


def upgrade() -> None:
    for table, column, literal in _NOT_NULL:
        op.execute(f'UPDATE "{table}" SET "{column}" = {literal} WHERE "{column}" IS NULL')
        op.execute(f'ALTER TABLE "{table}" ALTER COLUMN "{column}" SET NOT NULL')
    # d8b1c05e7742 gave started_epoch a server default; the model has none.
    op.execute("ALTER TABLE vad_sessions ALTER COLUMN started_epoch DROP DEFAULT")

    # One unique index on vad_sessions.call_id, named as the model names it.
    op.execute("ALTER TABLE vad_sessions DROP CONSTRAINT IF EXISTS vad_sessions_call_id_key")
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE schemaname = current_schema() AND indexname = 'ix_vad_sessions_call_id'
              AND indexdef NOT LIKE 'CREATE UNIQUE%'
          ) THEN
            DROP INDEX ix_vad_sessions_call_id;
          END IF;
        END $$;
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_vad_sessions_call_id ON vad_sessions (call_id)"
    )
    op.execute(
        "CREATE INDEX IF NOT EXISTS ix_vad_sessions_agent_id ON vad_sessions (agent_id)"
    )

    # clerk_org_id must be unique whichever route built the index.
    op.execute(
        """
        DO $$
        BEGIN
          IF EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE schemaname = current_schema() AND indexname = 'ix_workspaces_clerk_org_id'
              AND indexdef NOT LIKE 'CREATE UNIQUE%'
          ) THEN
            DROP INDEX ix_workspaces_clerk_org_id;
          END IF;
        END $$;
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS ix_workspaces_clerk_org_id "
        "ON workspaces (clerk_org_id)"
    )

    # The workspace pre-workspace rows point at. init_db used to seed it.
    op.execute(
        """
        INSERT INTO workspaces (id, name, industry, api_key_hint, timezone,
            rate_per_minute_usd, max_concurrent_calls, is_active, notes,
            created_at, updated_at)
        VALUES ('default', 'Default', '', '', 'UTC', 0.045, 5, TRUE,
            'Created automatically. Existing data belongs to this workspace.',
            now(), now())
        ON CONFLICT (id) DO NOTHING
        """
    )


def downgrade() -> None:
    # Reconciliation only converges two equivalent shapes; there is no older
    # shape worth restoring. Downgrading past 0006 is a restore from backup.
    pass
