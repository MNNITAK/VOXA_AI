"""The job queue: one runner at a time, at least once, and buried when hopeless (§5.6)."""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest  # noqa: E402
from sqlalchemy import select  # noqa: E402

from control_plane.db.models import DEFAULT_WORKSPACE_ID, Job, Workspace  # noqa: E402
from control_plane.db.session import init_db, session_scope  # noqa: E402
from control_plane.jobs import JobRunner, enqueue  # noqa: E402
from control_plane.jobs import queue  # noqa: E402
from control_plane.jobs import runner as runner_module  # noqa: E402
from control_plane.tenancy import get_scope, system_scope, with_scope  # noqa: E402
from core.utils.clock import FakeClock  # noqa: E402
from tests.db import system_session  # noqa: E402

WS = DEFAULT_WORKSPACE_ID
T0 = datetime(2026, 1, 5, 9, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
async def _database():
    await init_db()


@pytest.fixture
def kind() -> str:
    """Each test has the queue to itself."""
    return f"test.{uuid.uuid4().hex}"


async def add(kind: str, key: str | None = None, **kwargs) -> bool:
    with with_scope(WS):
        async with session_scope() as session:
            return await enqueue(
                session, kind, kwargs.pop("payload", {}), key=key or uuid.uuid4().hex,
                run_at=kwargs.pop("run_at", T0), **kwargs,
            )


async def jobs(kind: str) -> list[Job]:
    async with system_session() as session:
        return list((await session.execute(select(Job).where(Job.kind == kind).order_by(Job.id))).scalars())


async def claim(kind: str, owner: str = "one", *, now: datetime = T0, limit: int = 10):
    return await queue.claim(owner, kinds=[kind], limit=limit, now=now)


async def test_a_key_enqueues_once(kind):
    key = uuid.uuid4().hex
    assert sorted(await asyncio.gather(*(add(kind, key) for _ in range(5)))) == [False] * 4 + [True]
    (job,) = await jobs(kind)
    assert job.idempotency_key == f"{WS}:{key}" and job.workspace_id == WS


async def test_a_job_is_rolled_back_with_its_transaction(kind):
    with pytest.raises(RuntimeError), with_scope(WS):
        async with session_scope() as session:
            await enqueue(session, kind, {}, key=uuid.uuid4().hex, run_at=T0)
            raise RuntimeError
    assert await jobs(kind) == []


async def test_concurrent_claims_never_share_a_job(kind):
    for _ in range(12):
        await add(kind)
    claims = await asyncio.gather(*(claim(kind, f"r{n}", limit=5) for n in range(4)))
    ids = [job.id for claimed in claims for job in claimed]
    assert len(ids) == len(set(ids)) == 12


async def test_order_and_due_time(kind):
    await add(kind, payload={"n": "bulk"}, priority=100)
    await add(kind, payload={"n": "urgent"}, priority=50)
    await add(kind, payload={"n": "later"}, run_at=T0 + timedelta(seconds=10), priority=1)
    assert [j.payload["n"] for j in await claim(kind)] == ["urgent", "bulk"]
    assert [j.payload["n"] for j in await claim(kind, now=T0 + timedelta(seconds=10))] == ["later"]


async def test_a_lost_lease_fences_the_old_runner_out(kind):
    await add(kind)
    (old,) = await claim(kind, "old")
    assert await claim(kind, "new", now=T0 + timedelta(seconds=59)) == []
    assert await queue.heartbeat(old, now=T0 + timedelta(seconds=50))
    assert await claim(kind, "new", now=T0 + timedelta(seconds=100)) == []
    late = T0 + timedelta(seconds=111)
    (new,) = await claim(kind, "new", now=late)
    assert (old.attempt, new.attempt) == (1, 2)
    assert not await queue.heartbeat(old, now=late)
    assert not await queue.complete(old, now=late)
    assert not await queue.fail(old, "late", now=late)
    assert await queue.complete(new, now=late)
    assert (await jobs(kind))[0].status == "done"


async def test_failures_back_off_and_then_the_job_is_dead(kind):
    await add(kind, max_attempts=3)
    now, delays = T0, []
    for _ in range(3):
        (job,) = await claim(kind, now=now)
        await queue.fail(job, "boom", now=now)
        (row,) = await jobs(kind)
        if row.status == "queued":
            delays.append((row.run_at - now).total_seconds())
            now = row.run_at
    assert (delays, row.status, row.last_error) == ([15.0, 30.0], "dead", "boom")
    assert await claim(kind, now=now + timedelta(days=1)) == []


async def test_a_job_that_kills_its_runner_is_buried_too(kind):
    await add(kind, max_attempts=2)
    now = T0
    for _ in range(2):
        assert len(await claim(kind, now=now)) == 1
        now += timedelta(seconds=61)
    assert await claim(kind, now=now) == []
    assert (await jobs(kind))[0].status == "dead"


async def test_the_runner_scopes_retries_and_completes(kind):
    seen = []

    async def handler(job):
        seen.append((get_scope().workspace_id, job.payload["n"], job.attempt))
        if job.payload["n"] == 1 and job.attempt == 1:
            raise ValueError("once")

    for n in (1, 2):
        await add(kind, payload={"n": n})
    clock = FakeClock(T0)
    runner = JobRunner({kind: handler}, slots=1, clock=clock)
    assert await runner.drain() == 2
    clock.advance(15)
    assert await runner.drain() == 1
    assert seen == [(WS, 1, 1), (WS, 2, 1), (WS, 1, 2)]
    assert {job.status for job in await jobs(kind)} == {"done"}


async def test_a_platform_job_runs_in_a_system_scope(kind):
    with system_scope("test"):
        async with session_scope() as session:
            await enqueue(session, kind, {}, key=uuid.uuid4().hex, run_at=T0)
    seen = []

    async def handler(_job):
        seen.append(get_scope())

    await JobRunner({kind: handler}, slots=1, clock=FakeClock(T0)).drain()
    assert seen[0].reason == f"job.{kind}"


async def test_run_stops_with_its_jobs_finished_or_cut_off(kind, monkeypatch):
    monkeypatch.setattr(runner_module, "SHUTDOWN_S", 3)
    started, release = asyncio.Event(), asyncio.Event()
    finished = []

    async def handler(job):
        started.set()
        await (release.wait() if job.payload["quick"] else asyncio.sleep(60))
        finished.append(job.id)

    await add(kind, payload={"quick": True})
    await add(kind, payload={"quick": False})
    stop = asyncio.Event()
    running = asyncio.create_task(JobRunner({kind: handler}, slots=5, clock=FakeClock(T0)).run(stop))
    await asyncio.wait_for(started.wait(), 30)
    stop.set()
    release.set()
    await asyncio.wait_for(running, 30)
    quick, slow = await jobs(kind)
    assert (quick.status, slow.status) == ("done", "running")  # claimed again once its lease ends
    assert finished == [quick.id]


# -- turns ------------------------------------------------------------------------


async def _workspace() -> str:
    async with system_session() as session:
        workspace = Workspace(name="Turns")
        session.add(workspace)
    return workspace.id


async def _add_for(workspace: str, kind: str, count: int = 1, **kwargs) -> None:
    with with_scope(workspace):
        async with session_scope() as session:
            for _ in range(count):
                await enqueue(session, kind, {}, key=uuid.uuid4().hex, run_at=T0, **kwargs)


async def test_a_backlog_of_one_workspace_does_not_delay_another(kind):
    loud, modest = await _workspace(), await _workspace()
    await _add_for(loud, kind, 20)
    await _add_for(modest, kind)
    assert {j.workspace_id for j in await claim(kind, limit=2)} == {loud, modest}


async def test_the_most_urgent_job_of_any_workspace_comes_first(kind):
    loud, modest = await _workspace(), await _workspace()
    await _add_for(loud, kind, 5)
    await _add_for(modest, kind, 1)
    await _add_for(loud, kind, 1, priority=10)
    (first,) = await claim(kind, limit=1)
    (urgent,) = [j for j in await jobs(kind) if j.priority == 10]
    assert first.id == urgent.id


async def test_workspaces_with_nothing_running_come_first_whoever_claims(kind):
    loud, modest = await _workspace(), await _workspace()
    await _add_for(loud, kind, 6)
    assert len(await claim(kind, "one", limit=2)) == 2
    await _add_for(modest, kind, 3)
    assert [j.workspace_id for j in await claim(kind, "two", limit=2)] == [modest, modest]


async def test_one_workspace_never_fills_every_slot(kind):
    loud = await _workspace()
    await _add_for(loud, kind, 6)
    assert len(await queue.claim("one", kinds=[kind], limit=4, now=T0, per_workspace=3)) == 3
    assert await queue.claim("two", kinds=[kind], limit=4, now=T0, per_workspace=3) == []

    release, busy = asyncio.Event(), asyncio.Event()

    async def slow(job):
        if job.workspace_id == loud:
            busy.set()
            await release.wait()

    other, modest = f"{kind}.b", await _workspace()
    await _add_for(loud, other, 9)
    runner = JobRunner({other: slow}, slots=3, clock=FakeClock(T0))
    assert await runner._start_due() == 2
    await busy.wait()
    await _add_for(modest, other)
    assert await runner._start_due() == 1
    release.set()
    await runner.drain()


async def test_equal_workspaces_take_turns(kind):
    ring = [await _workspace() for _ in range(3)]
    for workspace in ring:
        await _add_for(workspace, kind, 3)
    order = []

    async def handler(job):
        order.append(job.workspace_id)

    await JobRunner({kind: handler}, slots=1, clock=FakeClock(T0)).drain()
    assert [set(order[n : n + 3]) for n in (0, 3, 6)] == [set(ring)] * 3
