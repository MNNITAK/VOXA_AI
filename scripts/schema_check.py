"""Compare a live database's schema with what the migrations build (ARCHITECTURE §16.3).

    python -m scripts.schema_check legacy   # before `alembic stamp`
    python -m scripts.schema_check head     # after `alembic upgrade head`

``legacy`` compares an unstamped, ``create_all``-built database with revision
d8b1c05e7742 and accepts only the differences that 0006 reconciles. ``head``
accepts none.

Reads the database in ``DATABASE_URL`` and changes nothing in it. The reference
is built in a temporary database on the same server, so the role needs CREATEDB
(the superuser, on the first deploy). Exits 1 if there is any other difference.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import secrets
import sys
from collections.abc import Iterable

import asyncpg
from sqlalchemy.engine import URL, make_url

from control_plane.db import migrate

#: One line per column, constraint and index. Names of constraints are left out:
#: they differ between the two routes and mean nothing.
CATALOG = """
SELECT 'column ' || c.relname || '.' || a.attname || ' ' || format_type(a.atttypid, a.atttypmod)
       || CASE WHEN a.attnotnull THEN ' NOT NULL' ELSE '' END
       || coalesce(' DEFAULT ' || pg_get_expr(d.adbin, d.adrelid), '')
FROM pg_attribute a
JOIN pg_class c ON c.oid = a.attrelid
LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p')
  AND a.attnum > 0 AND NOT a.attisdropped AND c.relname <> 'alembic_version'
UNION ALL
SELECT 'constraint ' || c.relname || ' ' || pg_get_constraintdef(k.oid)
FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid
WHERE c.relnamespace = 'public'::regnamespace AND c.relname <> 'alembic_version'
UNION ALL
SELECT 'index ' || pg_get_indexdef(i.indexrelid)
FROM pg_index i JOIN pg_class c ON c.oid = i.indrelid
WHERE c.relnamespace = 'public'::regnamespace AND c.relname <> 'alembic_version'
  AND NOT EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conindid = i.indexrelid)
"""

#: What 0006 reconciles; see its docstring. "-" is only in the reference, "+" only
#: in the live database.
RECONCILED_BY_0006 = [
    r"[-+] column vad_sessions\.(format_version|algorithm|config_version|config|frame_ms|frame_count"
    r"|started_epoch|dropped_chunks|summary|issues|created_at|updated_at) .*",
    r"[-+] column vad_chunks\.(frame_ms|codec) .*",
    r"- constraint vad_sessions UNIQUE \(call_id\)",
    r"[-+] index CREATE (UNIQUE )?INDEX ix_vad_sessions_call_id ON public\.vad_sessions .*\(call_id\)",
    r"\+ index CREATE INDEX ix_vad_sessions_agent_id ON public\.vad_sessions .*\(agent_id\)",
    r"[-+] index CREATE (UNIQUE )?INDEX ix_workspaces_clerk_org_id ON public\.workspaces .*\(clerk_org_id\)",
]
#: 0006 changes nullability and defaults of those columns, never their type.
_COLUMN = re.compile(r"[-+] column (\S+) (.*?)( NOT NULL)?( DEFAULT .*)?")


def unexpected(reference: Iterable[str], live: Iterable[str], allowed: Iterable[str]) -> list[str]:
    reference, live = set(reference), set(live)
    diff = [f"- {line}" for line in reference - live] + [f"+ {line}" for line in live - reference]
    types: dict[str, set[str]] = {}
    for line in diff:
        if match := _COLUMN.fullmatch(line):
            types.setdefault(match[1], set()).add(match[2])
    # A column on one side only, or with two types, is real drift.
    both = {name for name, found in types.items() if len(found) == 1} & {
        match[1]
        for match in map(_COLUMN.fullmatch, diff)
        if match and sum(line[2:].startswith(f"column {match[1]} ") for line in diff) == 2
    }
    allowed = [re.compile(pattern) for pattern in allowed]

    def accepted(line: str) -> bool:
        column = _COLUMN.fullmatch(line)
        if column and column[1] not in both:
            return False
        return any(pattern.fullmatch(line) for pattern in allowed)

    return sorted((line for line in diff if not accepted(line)), key=lambda line: (line[2:], line))


def _dsn(url: URL) -> str:
    return url.set(drivername="postgresql").render_as_string(hide_password=False)


async def _execute(url: URL, sql: str) -> None:
    conn = await asyncpg.connect(_dsn(url))
    try:
        await conn.execute(sql)
    finally:
        await conn.close()


async def _catalog(url: URL) -> list[str]:
    conn = await asyncpg.connect(_dsn(url))
    try:
        return [row[0] for row in await conn.fetch(CATALOG)]
    finally:
        await conn.close()


def check(database_url: str, against: str) -> list[str]:
    """Differences that must stop the deploy; empty when the schema is as expected."""
    live_url = make_url(database_url)
    scratch = live_url.set(database=f"schema_check_{secrets.token_hex(4)}")
    revision, allowed = (
        (migrate.LEGACY_REVISION, RECONCILED_BY_0006) if against == "legacy" else ("head", [])
    )
    live = asyncio.run(_catalog(live_url))
    asyncio.run(_execute(live_url, f'CREATE DATABASE "{scratch.database}"'))
    try:
        migrate.upgrade(scratch.render_as_string(hide_password=False), revision)
        reference = asyncio.run(_catalog(scratch))
    finally:
        asyncio.run(_execute(live_url, f'DROP DATABASE "{scratch.database}" WITH (FORCE)'))
    return unexpected(reference, live, allowed)


def main() -> None:
    from core.config.settings import get_settings

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("against", choices=["legacy", "head"])
    against = parser.parse_args().against
    if found := check(get_settings().database_url, against):
        print(f"The schema is NOT what revision {against} should be:", file=sys.stderr)
        print("\n".join(found), file=sys.stderr)
        raise SystemExit(1)
    print(f"ok: the schema matches {against}")


if __name__ == "__main__":
    main()
