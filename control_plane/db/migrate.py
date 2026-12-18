"""Programmatic access to Alembic: head lookup, upgrade, and the boot gate.

Alembic is the only route by which the schema changes (ARCHITECTURE A5/D1).
This module is what the application, the tests and the ``migrate`` service use
to talk to it, so the config (script location, URL precedence, logging) is
defined once.
"""

from __future__ import annotations

from sqlalchemy import text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import AsyncEngine

from core.config.settings import REPO_ROOT

#: The revision the pre-Alembic (``create_all``) schema corresponds to.
LEGACY_REVISION = "d8b1c05e7742"


class SchemaNotAtHead(RuntimeError):
    """The database is not at the Alembic head this build expects."""


class UnstampedDatabase(SchemaNotAtHead):
    """Tables exist but Alembic has no record of them.

    Images before W0-1 built the schema with ``create_all`` and could not stamp
    it. Upgrading would replay the first revision and fail on the first
    ``CREATE TABLE``; stamping blindly would hide real drift. So: stop, and let
    the operator verify (docs/ARCHITECTURE.md §16.3).
    """

    def __init__(self) -> None:
        super().__init__(
            "this database has application tables but no alembic revision: it was created "
            "by an older build, and `alembic upgrade head` cannot run on it. Nothing was "
            "changed. Follow the stamp-verify procedure in docs/ARCHITECTURE.md §16.3: "
            f"back up, compare the schema with revision {LEGACY_REVISION}, and only if they "
            f"match run `alembic stamp {LEGACY_REVISION}`, then the migrate service."
        )


_HAS_APP_TABLES = text(
    "SELECT to_regclass('agents') IS NOT NULL OR to_regclass('calls') IS NOT NULL"
)


def refuse_unstamped(connection: Connection) -> None:
    """Called by env.py before an upgrade from no revision (CLI and in-process alike)."""
    if connection.execute(_HAS_APP_TABLES).scalar():
        raise UnstampedDatabase


def alembic_config(url: str | None = None, *, configure_logger: bool = False):  # noqa: ANN201
    """An Alembic ``Config`` for this repo.

    ``url`` overrides the settings-derived URL (tests point at their private
    database this way). ``configure_logger`` is off for in-process use so
    Alembic's ``fileConfig`` does not reconfigure the application's logging.
    """
    from alembic.config import Config

    config = Config(str(REPO_ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(REPO_ROOT / "migrations"))
    config.attributes["configure_logger"] = configure_logger
    if url:
        config.set_main_option("sqlalchemy.url", url)
        config.attributes["url_from_caller"] = True
    return config


def head_revision() -> str:
    """The single head revision of the migration chain."""
    from alembic.script import ScriptDirectory

    heads = ScriptDirectory.from_config(alembic_config()).get_heads()
    if len(heads) != 1:
        raise RuntimeError(f"migration chain must have exactly one head, found {heads}")
    return heads[0]


def upgrade_head(url: str | None = None) -> None:
    """``alembic upgrade head``. Synchronous: env.py runs its own event loop.

    Call it from async code via ``asyncio.to_thread``.
    """
    upgrade(url, "head")


def upgrade(url: str | None, revision: str) -> None:
    from alembic import command

    command.upgrade(alembic_config(url), revision)


def downgrade(url: str | None, revision: str) -> None:
    from alembic import command

    command.downgrade(alembic_config(url), revision)


def stamp(url: str | None, revision: str) -> None:
    """Record ``revision`` without running anything. Operator use only (§16.3)."""
    from alembic import command

    command.stamp(alembic_config(url), revision)


def check(url: str | None = None) -> None:
    """``alembic check``: raises if the models and the migrations disagree."""
    from alembic import command

    command.check(alembic_config(url))


async def current_revision(engine: AsyncEngine) -> str | None:
    """The revision recorded in ``alembic_version``, or None if absent."""
    async with engine.connect() as conn:
        exists = (
            await conn.execute(text("SELECT to_regclass('alembic_version') IS NOT NULL"))
        ).scalar()
        if not exists:
            return None
        return (await conn.execute(text("SELECT version_num FROM alembic_version"))).scalar()


async def assert_at_head(engine: AsyncEngine) -> str:
    """Production boot gate (D1): refuse to run against a stale schema.

    The application never migrates a production database itself; the
    ``migrate`` service does, as the owner role. Starting against an older
    schema would fail later and less legibly, on whichever query first touches
    a missing column.
    """
    head = head_revision()
    current = await current_revision(engine)
    if current is None:
        async with engine.connect() as conn:
            await conn.run_sync(refuse_unstamped)
    if current != head:
        raise SchemaNotAtHead(
            f"database is at alembic revision {current!r}, this build needs {head!r}. "
            "Run `docker compose run --rm migrate` before starting."
        )
    return head
