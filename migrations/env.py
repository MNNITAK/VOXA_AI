"""Alembic environment.

Alembic coexists with ``init_db()`` rather than replacing it. ``create_all`` and
:func:`control_plane.db.session._ensure_schema` keep handling the additive
changes this product mostly makes - a new table, a new nullable column - so a
self-hosted operator's first experience is still ``docker compose up`` and not
``alembic upgrade head``.

Alembic is here for the changes those two cannot express: renames, type
narrowing, data backfills, and extension-dependent objects like the pgvector
indexes the knowledge base will need.

The URL always comes from the application settings, so migrations follow
``DATABASE_URL`` and never drift from where the app is actually pointed.
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

# Import the models so `Base.metadata` is fully populated for autogenerate.
from control_plane.db.models import Base
from core.config.settings import get_settings

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata

# Settings win over alembic.ini: one source of truth for where the data lives.
config.set_main_option("sqlalchemy.url", get_settings().database_url)


def _is_sqlite() -> bool:
    return "sqlite" in (config.get_main_option("sqlalchemy.url") or "")


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        # SQLite cannot ALTER most things in place; batch mode rebuilds the
        # table instead. A no-op on Postgres.
        render_as_batch=_is_sqlite(),
    )

    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
        render_as_batch=_is_sqlite(),
    )

    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )

    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)

    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
