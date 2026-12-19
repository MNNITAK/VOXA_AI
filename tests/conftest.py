"""Isolate the suite from the developer's ``.env``.

``Settings`` reads ``REPO_ROOT/.env`` for any field a caller does not pass, so
without this every test that constructs ``Settings`` inherits whatever the
machine happens to be configured for. That is a real defect and not a
theoretical one: configuring Clerk locally (``AUTH_PROVIDER=clerk``,
``AUTO_PROVISION_WORKSPACE=true``) silently turned four passing assertions red,
including two that guard tenant isolation — the tests were only green because
the file happened not to set those keys yet.

Tests must describe the code's behaviour, not the machine's configuration, so
the file is switched off for the whole session. Everything the suite genuinely
needs (``DATABASE_URL``, ``MASTER_KEY``) is set explicitly - the database here,
the master key by the test modules - which is why disabling the file loses
nothing.

Deliberately not solved by adding the missing keys to each test's defaults:
that fixes today's four failures and leaves the next ``.env`` key free to break
a different test, at a moment when nobody is looking at this file.

**Database.** The suite runs on Postgres only (ARCHITECTURE A5). Each pytest
process creates its *own* database next to ``TEST_DATABASE_URL`` (default: the
local pgvector container on port 55432), named ``voxa_test_<pid>_<rand>`` so
parallel worktrees and CI shards never share state, builds the schema with
``alembic upgrade head`` - the same route production uses - and drops it at the
end of the session. This happens at conftest import, before any test module can
import ``control_plane.db.session`` and bind the engine.
"""

from __future__ import annotations

from core.config.settings import Settings

# Mutated rather than subclassed because production code calls `Settings()`
# directly through `get_settings()`; a subclass would not be picked up.
Settings.model_config["env_file"] = None

# Several test modules keep their SQLite database at a fixed name under the
# temp dir. Two suites running at once (parallel worktrees, two terminals) then
# share one file and fail with "disk I/O error". A private temp dir per pytest
# process keeps those fixed names unique without touching every module. It has
# to happen here, at conftest import, because the modules read gettempdir() at
# their own import time.
import tempfile  # noqa: E402

tempfile.tempdir = tempfile.mkdtemp(prefix="voxa-tests-")


# --------------------------------------------------------------------------- #
#  Per-process Postgres database
# --------------------------------------------------------------------------- #

import asyncio  # noqa: E402
import os  # noqa: E402
import secrets  # noqa: E402

from sqlalchemy.engine import make_url  # noqa: E402

DEFAULT_TEST_DATABASE_URL = "postgresql+asyncpg://voxa:voxa@127.0.0.1:55432/voxa"

_base_url = make_url(os.environ.get("TEST_DATABASE_URL") or DEFAULT_TEST_DATABASE_URL)
TEST_DB_NAME = f"voxa_test_{os.getpid()}_{secrets.token_hex(3)}"
TEST_DATABASE_URL = _base_url.set(database=TEST_DB_NAME).render_as_string(hide_password=False)


def _admin_dsn() -> str:
    # asyncpg wants a plain libpq-style DSN, without the +asyncpg driver suffix.
    return _base_url.set(drivername="postgresql").render_as_string(hide_password=False)


async def _admin(sql: str) -> None:
    import asyncpg

    conn = await asyncpg.connect(_admin_dsn())
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


def _create_test_database() -> None:
    asyncio.run(_admin(f'CREATE DATABASE "{TEST_DB_NAME}"'))
    os.environ["DATABASE_URL"] = TEST_DATABASE_URL
    os.environ.pop("MIGRATE_DATABASE_URL", None)
    os.environ["DB_NULL_POOL"] = "true"
    # One database, hundreds of sign-ins; tests of the limit pass their own.
    os.environ["MAX_NEW_WORKSPACES_PER_DAY"] = "1000000"
    # Never a real call from a test (ARCHITECTURE §1.1 rule 7).
    os.environ["TELEPHONY_BACKEND"] = "fake"
    # Tests dial when they choose to (tests.calls.run_dials).
    os.environ["BACKGROUND_LOOPS"] = "false"
    # Tests leave calls "in progress"; those of the limit set their own.
    os.environ["MAX_CONCURRENT_CALLS"] = "1000000"
    # /internal/v1 is closed without one, even in development.
    os.environ["SERVICE_TOKEN"] = "test-service-token"

    from control_plane.db.migrate import upgrade_head

    upgrade_head(TEST_DATABASE_URL)


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    if os.environ.get("KEEP_TEST_DATABASE"):
        return
    try:
        asyncio.run(_admin(f'DROP DATABASE IF EXISTS "{TEST_DB_NAME}" WITH (FORCE)'))
    except Exception as exc:  # noqa: BLE001 - cleanup must not mask test results
        print(f"warning: could not drop test database {TEST_DB_NAME}: {exc}")


_create_test_database()


import pytest  # noqa: E402


@pytest.fixture
async def gate_open(monkeypatch):
    """The default workspace may call anybody, at any hour and as often as it likes."""
    from control_plane.db.session import init_db
    from tests.gate import open_the_gate

    await init_db()
    await open_the_gate(monkeypatch)
