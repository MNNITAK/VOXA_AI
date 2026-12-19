"""The stamp-verify gate of the first deploy (ARCHITECTURE §16.3 step 3)."""

from __future__ import annotations

import asyncio
import secrets
from pathlib import Path

import asyncpg
import pytest
from sqlalchemy.engine import make_url

from control_plane.db import migrate
from scripts.schema_check import check
from tests.conftest import TEST_DATABASE_URL

LEGACY_SQL = Path(__file__).parent / "fixtures" / "legacy_create_all.sql"


def _execute(url: str, sql: str) -> None:
    async def go() -> None:
        conn = await asyncpg.connect(
            make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)
        )
        try:
            await conn.execute(sql)
        finally:
            await conn.close()

    asyncio.run(go())


@pytest.fixture
def live():
    """A database as the live server has it: create_all tables, no alembic_version."""
    name = f"voxa_schema_{secrets.token_hex(4)}"
    url = make_url(TEST_DATABASE_URL).set(database=name).render_as_string(hide_password=False)
    _execute(TEST_DATABASE_URL, f'CREATE DATABASE "{name}"')
    try:
        _execute(url, LEGACY_SQL.read_text())
        yield url
    finally:
        _execute(TEST_DATABASE_URL, f'DROP DATABASE "{name}" WITH (FORCE)')


def test_the_live_schema_passes_then_upgrades_to_exactly_head(live) -> None:
    assert check(live, "legacy") == []
    migrate.stamp(live, migrate.LEGACY_REVISION)
    migrate.upgrade_head(live)
    assert check(live, "head") == []


@pytest.mark.parametrize(
    "drift, expected",
    [
        ("ALTER TABLE calls ADD COLUMN surprise text", "+ column calls.surprise text"),
        ("ALTER TABLE calls DROP COLUMN summary", "- column calls.summary"),
        ("DROP INDEX ix_agents_active", "- index CREATE INDEX ix_agents_active"),
        ("CREATE TABLE notes_old (id int)", "+ column notes_old.id integer"),
        # On a column 0006 does touch, but not in a way it repairs.
        ("ALTER TABLE vad_chunks ALTER COLUMN codec TYPE text", "+ column vad_chunks.codec text"),
        ("ALTER TABLE vad_sessions DROP COLUMN summary", "- column vad_sessions.summary"),
    ],
)
def test_any_other_drift_stops_the_deploy(live, drift, expected) -> None:
    _execute(live, drift)
    assert any(line.startswith(expected) for line in check(live, "legacy"))


def test_head_accepts_no_difference(live) -> None:
    assert check(live, "head")
