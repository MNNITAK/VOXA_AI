"""Async database engine and session factory (Postgres only)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from control_plane.db import migrate
from control_plane.tenancy.guard import install_guard
from core.config.settings import get_settings

logger = logging.getLogger(__name__)

_settings = get_settings()

engine = create_async_engine(
    _settings.database_url,
    echo=False,
    future=True,
    # An error would quote the row: brief contents, phone numbers, hashes.
    hide_parameters=True,
    pool_pre_ping=True,
    # asyncpg connections belong to the event loop that opened them. The test
    # suite gives every test its own loop, so a pooled connection would be
    # handed to a loop it does not belong to; DB_NULL_POOL opens one per use.
    **({"poolclass": NullPool} if _settings.db_null_pool else {}),
)

SessionLocal = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

# Every statement needs a scope (control_plane.tenancy): a tenant sees its own
# workspace, system code says why it runs unscoped, and anything else raises.
install_guard(SessionLocal, engine)


async def init_db() -> None:
    """Bring the schema to the expected revision, or refuse to start.

    Alembic is authoritative (ARCHITECTURE A5/D1); there is no ``create_all``.

    * **Production**: the boot gate. The database must already be at the
      Alembic head - the one-shot ``migrate`` service applies revisions as the
      owner role, and the app role cannot run DDL. Anything else raises
      :class:`~control_plane.db.migrate.SchemaNotAtHead` and the process exits.
    * **Development / test**: ``alembic upgrade head`` is run in-process when
      the database is behind, so ``docker compose up`` still just works.
    """
    if not _settings.database_url.startswith("postgresql"):
        raise RuntimeError(
            "DATABASE_URL must point at Postgres (postgresql+asyncpg://...). "
            "SQLite is no longer supported: the schema uses jsonb, arrays and pgvector."
        )

    if _settings.is_production:
        head = await migrate.assert_at_head(engine)
    else:
        head = migrate.head_revision()
        if await migrate.current_revision(engine) != head:
            url = _settings.migrate_database_url or _settings.database_url
            await asyncio.to_thread(migrate.upgrade_head, url)
    logger.info("database ready at %s (revision %s)", _sanitise(_settings.database_url), head)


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
