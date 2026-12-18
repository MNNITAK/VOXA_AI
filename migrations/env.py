"""Alembic environment.

Alembic is the single authority on the schema (docs/ARCHITECTURE.md A5, D1).
There is no ``create_all`` path any more: development boots run
``alembic upgrade head`` from :func:`control_plane.db.session.init_db`, and a
production boot refuses to start unless the database is already at head (the
one-shot ``migrate`` service applies revisions as the ``voxa_owner`` role).

The URL comes from the application settings so migrations never drift from
where the app is pointed: ``MIGRATE_DATABASE_URL`` (the DDL-capable owner role)
when set, otherwise ``DATABASE_URL``.
"""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from sqlalchemy import pool
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context

# Import the models package so `Base.metadata` is fully populated.
from control_plane.db.migrate import refuse_unstamped
from control_plane.db.models import Base
from core.config.settings import get_settings

config = context.config

if config.config_file_name is not None and config.attributes.get("configure_logger", True):
    fileConfig(config.config_file_name, disable_existing_loggers=False)

target_metadata = Base.metadata

# An explicit URL handed in by the caller (tests, init_db) wins; otherwise the
# settings decide, preferring the owner role.
if not config.attributes.get("url_from_caller"):
    _settings = get_settings()
    config.set_main_option(
        "sqlalchemy.url", _settings.migrate_database_url or _settings.database_url
    )


def _include_object(obj, name, type_, reflected, compare_to):  # noqa: ANN001
    # alembic_version is Alembic's own bookkeeping, not part of the model.
    if type_ == "table" and name == "alembic_version":
        return False
    return True


def _configure(**kwargs) -> None:  # noqa: ANN003
    context.configure(
        target_metadata=target_metadata,
        compare_type=True,
        include_object=_include_object,
        **kwargs,
    )


def run_migrations_offline() -> None:
    _configure(
        url=config.get_main_option("sqlalchemy.url"),
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    _configure(connection=connection)
    migration = context.get_context()
    # `stamp` and `check` must still work on such a database; `upgrade` must not.
    if migration.opts["fn"].__name__ == "upgrade" and not migration.get_current_heads():
        refuse_unstamped(connection)
    # End the read transaction, or Alembic treats it as the caller's and never commits.
    connection.rollback()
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
