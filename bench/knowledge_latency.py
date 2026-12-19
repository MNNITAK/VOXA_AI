"""How long a caller's question to the documents takes (ARCHITECTURE §13). Target: p95 < 300 ms.

Fills a database of its own with 20 workspaces, each at the limit of 20 sources,
and measures ``knowledge.search`` first at rest, then while other documents are
stored and embedded. The hot cache does not help: every question is a new one.

    python -m bench.knowledge_latency                                # by words alone
    python -m bench.knowledge_latency --embedder http://localhost:8100
    python -m bench.knowledge_latency --check                        # exit 1 above the target

Needs the Postgres of the tests (``TEST_DATABASE_URL``), where it creates and
drops a database. Its passages get random vectors, which cost the same to search.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import random
import secrets
import statistics
import sys
import time

TARGET_MS = 300.0
WORKSPACES, SOURCES, PASSAGES = 20, 20, 25
WORDS = (
    "fee class admission date school bus uniform exam lunch sports music library teacher parent office "
    "document certificate payment discount holiday summer winter term result form online visit campus"
).split()


def _text(rng: random.Random, n: int) -> str:
    words = " ".join(rng.choices(WORDS, k=90))
    return f"Section {n}: the {rng.choice(WORDS)} fee for class {rng.randint(1, 12)} is Rs {rng.randint(1, 99)},500. {words}"


def _vector(rng: random.Random) -> list[float]:
    vector = [rng.gauss(0, 1) for _ in range(384)]
    length = sum(x * x for x in vector) ** 0.5
    return [x / length for x in vector]


async def _fill(rng: random.Random) -> list[str]:
    from sqlalchemy import insert

    from control_plane.db.models import KnowledgeChunk, KnowledgeSource, Workspace
    from control_plane.db.session import session_scope
    from control_plane.tenancy import with_scope

    ids = []
    for w in range(WORKSPACES):
        workspace_id = f"bench-{w}"
        ids.append(workspace_id)
        with with_scope(workspace_id):
            async with session_scope() as session:
                for n in range(SOURCES):
                    source = KnowledgeSource(kind="file", title=f"file {n}", status="ready", chunk_count=PASSAGES)
                    session.add(source)
                    await session.flush()
                    await session.execute(insert(KnowledgeChunk), [
                        {"workspace_id": workspace_id, "source_id": source.id, "seq": seq, "text": _text(rng, seq),
                         "embedding": _vector(rng)}
                        for seq in range(PASSAGES)
                    ])
    return ids


async def _ask(ids: list[str], rng: random.Random, count: int) -> list[float]:
    from control_plane.knowledge.search import search
    from control_plane.tenancy import with_scope

    took = []
    for n in range(count):
        question = f"{rng.choice(WORDS)} {rng.choice(WORDS)} ki fees class {rng.randint(1, 12)} number {n} {rng.random()}"
        started = time.perf_counter()
        with with_scope(rng.choice(ids)):
            await search(question, agent_id=None, limit=3, also=[f"What is the {rng.choice(WORDS)} fee {n}?"])
        took.append((time.perf_counter() - started) * 1000)
    return took


async def _ingest(ids: list[str], rng: random.Random) -> None:
    """Store and embed documents without a pause."""
    from control_plane.db.models import KnowledgeSource
    from control_plane.db.session import session_scope
    from control_plane.jobs.runner import JobRunner
    from control_plane.knowledge import service
    from control_plane.knowledge.feature import FEATURE
    from control_plane.tenancy import with_scope
    from core.utils.clock import system_clock

    while True:
        with with_scope(ids[0]):
            async with session_scope() as session:
                data = "\n\n".join(_text(rng, n) for n in range(200)).encode()
                source = KnowledgeSource(kind="file", title="load", raw=data, size_bytes=len(data))
                session.add(source)
                await session.flush()
                await service._enqueue(session, service.INGEST_JOB, source, system_clock.now())
        await JobRunner(FEATURE.slow_jobs, slots=1).drain()


def _report(name: str, took: list[float]) -> float:
    p95 = statistics.quantiles(took, n=20)[-1]
    print(f"{name:<17} p50 {statistics.median(took):6.1f} ms   p95 {p95:6.1f} ms   max {max(took):6.1f} ms")
    return p95


async def _run(count: int) -> float:
    from control_plane.db.session import dispose_db, init_db

    await init_db()
    rng = random.Random(7)
    ids = await _fill(rng)
    print(f"{WORKSPACES} workspaces, {WORKSPACES * SOURCES * PASSAGES} passages, {count} questions each")
    await _ask(ids, rng, 20)  # connections and caches
    worst = _report("at rest", await _ask(ids, rng, count))
    load = asyncio.create_task(_ingest(ids, rng))
    await asyncio.sleep(1.0)
    worst = max(worst, _report("during an ingest", await _ask(ids, rng, count)))
    if load.done():
        load.result()
    load.cancel()
    await asyncio.gather(load, return_exceptions=True)
    await dispose_db()
    return worst


async def _admin(dsn: str, sql: str) -> None:
    import asyncpg

    connection = await asyncpg.connect(dsn)
    try:
        await connection.execute(sql)
    finally:
        await connection.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--embedder", default="", help="address of a running embedder service")
    parser.add_argument("--questions", type=int, default=200)
    parser.add_argument("--check", action="store_true", help=f"fail when p95 is above {TARGET_MS:.0f} ms")
    args = parser.parse_args()

    from sqlalchemy.engine import make_url

    base = make_url(os.environ.get("TEST_DATABASE_URL") or "postgresql+asyncpg://voxa:voxa@127.0.0.1:55432/voxa")
    name = f"voxa_bench_{os.getpid()}_{secrets.token_hex(3)}"
    admin = base.set(drivername="postgresql").render_as_string(hide_password=False)
    # Before anything reads the settings. Never the database of an .env file.
    os.environ["DATABASE_URL"] = base.set(database=name).render_as_string(hide_password=False)
    os.environ["MIGRATE_DATABASE_URL"] = ""
    os.environ["EMBEDDER_URL"] = args.embedder
    asyncio.run(_admin(admin, f'CREATE DATABASE "{name}"'))
    try:
        worst = asyncio.run(_run(args.questions))
    finally:
        asyncio.run(_admin(admin, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
    return 1 if args.check and worst > TARGET_MS else 0


if __name__ == "__main__":
    sys.exit(main())
