"""How long the owner's dashboard takes with 100,000 calls (§11.2 B5).

    python -m bench.business_queries            # times
    python -m bench.business_queries --plans    # and the plan of every query

Fills a database of its own next to ``TEST_DATABASE_URL`` with one workspace of
100,000 calls with their briefs, 20,000 leads and 200,000 events, among others of the same size
together, and drops it.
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
from datetime import UTC, datetime, timedelta

CALLS, LEADS, EVENTS = 100_000, 20_000, 200_000
ROUNDS = 7
TARGET_MS = 1_000.0
BIG, OTHERS = "bench-big", [f"bench-{n}" for n in range(4)]


async def _fill(now: datetime) -> None:
    from sqlalchemy import insert

    from control_plane.db.models import Call, CallBrief, Contact, Event, Lead
    from control_plane.db.session import session_scope
    from control_plane.tenancy import with_scope

    rng = random.Random(1)

    def ago() -> datetime:
        return now - timedelta(seconds=rng.randrange(90 * 86_400))

    # As wide as a real one: what is said is stored apart, but the plan is not.
    metadata = {"plan": {"agent_config": {"system_prompt": "x" * 1_500}}}
    statuses = ["completed"] * 6 + ["no_answer"] * 3 + ["failed"]
    for whose, share in [(BIG, 1.0), *((w, 0.25) for w in OTHERS)]:
        with with_scope(whose):
            contacts = [f"{whose}-c{n}" for n in range(int(LEADS * share))]
            tables = {
                Contact: [
                    {"id": c, "workspace_id": whose, "phone_number": f"+91{n:010d}", "name": f"Person {n}",
                     "tags": [], "fields": {}} for n, c in enumerate(contacts)
                ],
                Lead: [
                    {"id": f"{c}-l", "workspace_id": whose, "contact_id": c, "created_at": ago(),
                     "stage": rng.choice(["new", "contacted", "qualified", "booked", "won", "lost"]),
                     "score": rng.randrange(101), "temperature": rng.choice(["hot", "warm", "cold", "cold"]),
                     "interactions": 1, "last_interaction_at": ago(), "signals": {"intent": 0.5}, "tags": []}
                    for c in contacts
                ],
                CallBrief: (
                    {"id": f"{whose}-b{n}", "workspace_id": whose, "kind": "followup", "contact_id": contacts[n % len(contacts)],
                     "lead_id": f"{contacts[n % len(contacts)]}-l", "target_phone": "+910000000000",
                     "status": "scheduled" if n % 100 == 0 else "completed", "self_demo": n % 500 == 1,
                     "next_attempt_at": now + timedelta(minutes=n) if n % 100 == 0 else None,
                     "requested_purpose": "service", "spec": {"objective": "x" * 800}}
                    for n in range(int(CALLS * share))
                ),
                Call: (
                    {"id": f"{whose}-{n}", "workspace_id": whose, "created_at": at, "status": status, "brief_id": f"{whose}-b{n}",
                     "answered_at": at if status == "completed" else None, "contact_id": rng.choice(contacts),
                     "direction": rng.choice(["inbound", "outbound"]), "language": rng.choice(["hi-IN", "en-IN"]),
                     "duration_s": 60.0, "cost_total": 0.03, "principal": "third_party", "call_metadata": metadata,
                     "providers_used": {"stt": "sarvam", "tts": "sarvam", "llm": "openai"}, "turns": 4,
                     "metrics": {"turn_detail": [{"response_ms": 900, "llm_ttft_ms": 400}] * 4},
                     "cost_breakdown": {"stt": 0.01, "llm": 0.01, "tts": 0.01}}
                    for n in range(int(CALLS * share)) for at, status in [(ago(), rng.choice(statuses))]
                ),
                Event: (
                    {"workspace_id": whose, "type": "appointment.booked" if n % 2_000 == 0 else "call.ended",
                     "occurred_at": ago(), "dispatched_at": now, "event_uid": f"{whose}-{n}",
                     "payload": {"start": (now + timedelta(days=n % 9)).isoformat(), "caller_name": "Asha"}}
                    for n in range(int(EVENTS * share))
                ),
            }
            for model, rows in tables.items():
                batch: list[dict] = []
                for row in rows:
                    batch.append(row)
                    if len(batch) == 2_000:
                        async with session_scope() as session:
                            await session.execute(insert(model), batch)
                        batch = []
                if batch:
                    async with session_scope() as session:
                        await session.execute(insert(model), batch)


async def _measure(plans: bool) -> dict[str, float]:
    from sqlalchemy import event, text

    from control_plane.business import digest, queries
    from control_plane.db.session import engine, session_scope
    from control_plane.services import analytics
    from control_plane.tenancy import with_scope

    now = datetime.now(UTC)
    work = {
        "home": lambda s: queries.home(s, now=now),
        "analytics, 7 days": lambda s: queries.analytics(s, now=now, days=7, demo=False),
        "analytics, 30 days": lambda s: queries.analytics(s, now=now, days=30, demo=False),
        "analytics, 90 days": lambda s: queries.analytics(s, now=now, days=90, demo=False),
        "daily summary": lambda s: _summary(s, queries, digest, now),
        "technical: overview": lambda s: analytics.overview(s, days=90),
        "technical: providers": lambda s: analytics.provider_usage(s, days=90),
        "technical: latency": lambda s: analytics.latency_breakdown(s, days=30),
    }
    ran: dict[str, object] = {}

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _note(_conn, _cursor, statement, parameters, _context, _many):
        ran[statement] = parameters

    typical = {}
    with with_scope(BIG):
        for name, read in work.items():
            took = []
            ran.clear()
            for _ in range(ROUNDS):
                async with session_scope() as session:
                    start = time.perf_counter()
                    await read(session)
                    took.append((time.perf_counter() - start) * 1000)
            typical[name] = statistics.median(took)
            print(f"{name:24} median {typical[name]:7.1f} ms   worst {max(took):7.1f} ms")
            if plans:
                statements = {k: v for k, v in ran.items() if k.startswith("SELECT")}
                async with engine.connect() as connection:
                    driver = (await connection.get_raw_connection()).driver_connection
                    for statement, parameters in statements.items():
                        rows = await driver.fetch(f"EXPLAIN (ANALYZE, BUFFERS) {statement}", *parameters)
                        print("\n".join(f"    {row[0]}" for row in rows), "\n")
    async with engine.connect() as connection:  # leave the pool clean
        await connection.execute(text("SELECT 1"))
    return typical


async def _summary(session, queries, digest, now):
    who = await queries.owner(session)
    return await digest.summary(session, who, now.date())


async def _run(plans: bool) -> bool:
    import asyncpg
    from sqlalchemy.engine import make_url

    from control_plane.db.migrate import upgrade_head
    from control_plane.db.session import dispose_db
    from core.config.settings import get_settings

    url = make_url(get_settings().database_url)
    admin = url.set(drivername="postgresql", database="postgres").render_as_string(hide_password=False)
    connection = await asyncpg.connect(admin)
    await connection.execute(f'CREATE DATABASE "{url.database}"')
    try:
        await asyncio.to_thread(upgrade_head, get_settings().database_url)
        await _fill(datetime.now(UTC))
        own = await asyncpg.connect(url.set(drivername="postgresql").render_as_string(hide_password=False))
        await own.execute("VACUUM ANALYZE")
        await own.close()
        typical = await _measure(plans)
    finally:
        await dispose_db()
        await connection.execute(f'DROP DATABASE "{url.database}" WITH (FORCE)')
        await connection.close()
    return max(typical.values()) <= TARGET_MS


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--plans", action="store_true", help="print EXPLAIN ANALYZE of every query")
    parser.add_argument("--check", action="store_true", help=f"fail above {TARGET_MS:.0f} ms")
    args = parser.parse_args()

    from cryptography.fernet import Fernet
    from sqlalchemy.engine import make_url

    base = make_url(os.environ.get("TEST_DATABASE_URL") or "postgresql+asyncpg://voxa:voxa@127.0.0.1:55432/voxa")
    name = f"bench_business_{secrets.token_hex(4)}"
    os.environ["DATABASE_URL"] = base.set(database=name).render_as_string(hide_password=False)
    os.environ["MIGRATE_DATABASE_URL"] = ""
    os.environ["MASTER_KEY"] = Fernet.generate_key().decode()
    if not asyncio.run(_run(args.plans)) and args.check:
        sys.exit(1)


if __name__ == "__main__":
    main()
