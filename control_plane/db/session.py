"""Async database engine and session factory."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import Table, text
from sqlalchemy.engine import Dialect
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.schema import Column

from control_plane.db.models import DEFAULT_WORKSPACE_ID, Base
from core.config.settings import REPO_ROOT, get_settings

logger = logging.getLogger(__name__)

_settings = get_settings()

engine = create_async_engine(
    _settings.database_url,
    echo=False,
    future=True,
    # SQLite rejects cross-thread connection sharing by default, and the async
    # driver legitimately hands connections between tasks.
    connect_args={"check_same_thread": False} if "sqlite" in _settings.database_url else {},
    pool_pre_ping="sqlite" not in _settings.database_url,
)

SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


async def init_db() -> None:
    """Create tables, add any new columns, and apply SQLite pragmas.

    ``create_all`` is intentional rather than a migration tool: this is a
    self-hosted product where the operator's first experience should be
    ``docker compose up``, not ``alembic upgrade head``. Alembic slots in
    later without changing anything above this layer.

    The gap ``create_all`` leaves is that it only ever *creates* - it skips a
    table that already exists, so a new column or index on an existing table
    never appears. :func:`_ensure_schema` closes that for the additive changes
    this product actually makes. The first genuinely destructive change (a
    rename, a type narrowing, a backfill that cannot be expressed as a default)
    is the point to bring in Alembic.
    """
    async with engine.begin() as conn:
        if "sqlite" in _settings.database_url:
            # WAL lets the API read while the worker writes call records -
            # without it concurrent calls hit "database is locked".
            await conn.execute(text("PRAGMA journal_mode=WAL"))
            await conn.execute(text("PRAGMA busy_timeout=5000"))
            await conn.execute(text("PRAGMA foreign_keys=ON"))
        await conn.run_sync(Base.metadata.create_all)
        await _ensure_schema(conn)
        await _seed_default_workspace(conn)
        await _stamp_alembic_head(conn)
    logger.info("database ready at %s", _sanitise(_settings.database_url))


async def _stamp_alembic_head(conn: Any) -> None:
    """Record that a ``create_all``-built database is already at the latest revision.

    ``create_all`` and Alembic describe the same schema by two routes, so a
    database built by the former and then handed to ``alembic upgrade head``
    would try to create tables that already exist and fail. Stamping closes that:
    the schema ``create_all`` just produced *is* head, so saying so makes a later
    upgrade a no-op instead of a collision.

    Only ever writes when no version is recorded yet. An operator part-way
    through a migration has a version we must not overwrite.
    """
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory
    except ImportError:  # pragma: no cover - alembic is a declared dependency
        return

    try:
        config = Config()
        config.set_main_option("script_location", str(REPO_ROOT / "migrations"))
        head = ScriptDirectory.from_config(config).get_current_head()
    except Exception as exc:  # noqa: BLE001 - never block startup over this
        logger.debug("could not resolve alembic head, skipping stamp: %s", exc)
        return

    if not head:
        return

    await conn.execute(
        text("CREATE TABLE IF NOT EXISTS alembic_version (version_num VARCHAR(32) NOT NULL)")
    )
    existing = (await conn.execute(text("SELECT version_num FROM alembic_version"))).first()
    if existing is not None:
        return

    await conn.execute(
        text("INSERT INTO alembic_version (version_num) VALUES (:v)"), {"v": head}
    )
    logger.info("stamped database at alembic revision %s", head)


async def _ensure_schema(conn: Any) -> None:
    """Add columns and indexes that exist in the models but not in the database.

    Additive only, and idempotent - it runs on every boot. A column that is
    ``NOT NULL`` without a scalar default cannot be added to a table that
    already holds rows, so those are skipped loudly rather than crashing
    startup for every operator.
    """
    is_sqlite = "sqlite" in _settings.database_url

    for table in Base.metadata.sorted_tables:
        existing = await _existing_columns(conn, table.name, is_sqlite=is_sqlite)
        if not existing:
            continue  # create_all just made it, or will next boot

        for column in table.columns:
            if column.name in existing:
                continue
            ddl = _add_column_ddl(table, column, conn.dialect)
            if ddl is None:
                logger.error(
                    "cannot add %s.%s automatically (NOT NULL with no default) - "
                    "add it by hand",
                    table.name,
                    column.name,
                )
                continue
            await conn.execute(text(ddl))
            logger.info("schema: added column %s.%s", table.name, column.name)

        # create_all skips indexes on a pre-existing table, so new ones need
        # the same treatment. IF NOT EXISTS is supported by SQLite and Postgres.
        for index in table.indexes:
            columns = ", ".join(f'"{c.name}"' for c in index.columns)
            unique = "UNIQUE " if index.unique else ""
            await conn.execute(
                text(
                    f'CREATE {unique}INDEX IF NOT EXISTS "{index.name}" '
                    f'ON "{table.name}" ({columns})'
                )
            )


async def _existing_columns(conn: Any, table: str, *, is_sqlite: bool) -> set[str]:
    if is_sqlite:
        rows = await conn.execute(text(f'PRAGMA table_info("{table}")'))
        return {row[1] for row in rows}
    rows = await conn.execute(
        text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_name = :t AND table_schema = current_schema()"
        ),
        {"t": table},
    )
    return {row[0] for row in rows}


def _add_column_ddl(table: Table, column: Column[Any], dialect: Dialect) -> str | None:
    """Render ``ALTER TABLE ... ADD COLUMN``, or None if it cannot be done safely."""
    default = _scalar_default(column, dialect)
    if not column.nullable and default is None:
        return None

    parts = [
        f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" '
        f"{column.type.compile(dialect)}"
    ]
    if default is not None:
        parts.append(f"DEFAULT {default}")
    if not column.nullable:
        parts.append("NOT NULL")
    return " ".join(parts)


def _scalar_default(column: Column[Any], dialect: Dialect | None = None) -> str | None:
    """The column's default rendered as SQL, if it has a usable scalar one.

    Callable defaults (``uuid4``, ``_now``) are Python-side and have no SQL
    equivalent, so they are treated as absent - which is correct, because a
    column needing one of those is not one we can backfill with a constant.
    """
    if column.default is None or not column.default.is_scalar:
        return None
    value = column.default.arg
    if isinstance(value, bool):
        # SQLite stores booleans as integers and has always accepted 1/0 here.
        # Postgres types the column BOOLEAN and rejects `DEFAULT 1` outright,
        # so it needs a real boolean literal.
        if dialect is not None and dialect.name != "sqlite":
            return "TRUE" if value else "FALSE"
        return "1" if value else "0"
    if isinstance(value, (int, float)):
        return str(value)
    if isinstance(value, str):
        escaped = value.replace("'", "''")
        return f"'{escaped}'"
    return None


async def _seed_default_workspace(conn: Any) -> None:
    """Guarantee the workspace that pre-workspace rows point at exists."""
    existing = await conn.execute(
        text("SELECT 1 FROM workspaces WHERE id = :id"), {"id": DEFAULT_WORKSPACE_ID}
    )
    if existing.first() is not None:
        return
    await conn.execute(
        text(
            "INSERT INTO workspaces (id, name, industry, api_key_hint, timezone, "
            "  rate_per_minute_usd, max_concurrent_calls, is_active, notes, "
            "  created_at, updated_at) "
            # is_active is bound rather than inlined: a literal 1 is fine on
            # SQLite but Postgres types the column BOOLEAN and rejects it.
            "VALUES (:id, :name, '', '', 'UTC', 0.045, 5, :is_active, "
            "  'Created automatically. Existing data belongs to this workspace.', "
            "  CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
        ),
        {"id": DEFAULT_WORKSPACE_ID, "name": "Default", "is_active": True},
    )
    logger.info("created default workspace")


async def dispose_db() -> None:
    await engine.dispose()


@asynccontextmanager
async def session_scope() -> AsyncIterator[AsyncSession]:
    """Transactional scope for background work (worker, schedulers)."""
    async with SessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def get_session() -> AsyncIterator[AsyncSession]:
    """FastAPI dependency."""
    async with SessionLocal() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


def _sanitise(url: str) -> str:
    """Strip credentials before logging a database URL."""
    if "@" not in url:
        return url
    scheme, _, rest = url.partition("://")
    return f"{scheme}://***@{rest.rpartition('@')[2]}"
