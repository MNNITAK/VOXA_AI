"""The guard itself, below the API: what each scope can do to the database.

``mine`` and ``theirs`` are the same rows in two workspaces. Every test asks for
everything and must get only ``mine``, or an error - never ``theirs``.
"""

from __future__ import annotations

import ast
import asyncio
import uuid
from pathlib import Path

import pytest
from sqlalchemy import delete, func, insert, select, text, union_all, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import aliased, joinedload, selectinload

from control_plane.db.models import (
    Agent,
    Base,
    Call,
    Campaign,
    CampaignContact,
    Contact,
    Credential,
    Event,
    Job,
    PhoneNumber,
    SystemFlag,
    User,
    Workspace,
)
from control_plane.db.session import engine, session_scope
from control_plane.tenancy import current, system_scope, with_scope
from control_plane.tenancy.guard import (
    _FILTER_COLUMN,
    REFERENCES,
    CrossTenantReference,
    CrossTenantWrite,
    UnguardedStatement,
)
from control_plane.tenancy.platform import platform_read
from control_plane.tenancy.queries import NotFound, get_scoped, locate, require_scoped
from control_plane.tenancy.scope import ScopeMissing
from tests.db import system_session
from tests.isolation.registry import phone

ROOT = Path(__file__).resolve().parents[2]


class Side:
    """One workspace with one of everything."""

    async def fill(self) -> Side:
        self.ws, self.user = str(uuid.uuid4()), str(uuid.uuid4())
        async with system_session() as s:
            s.add_all([
                Workspace(id=self.ws, name=self.ws), User(id=self.user, external_id=self.user),
            ])
            await s.flush()
            self.agent = await self._add(s, Agent(name="x", config={}))
            self.contact = await self._add(s, Contact(phone_number=phone()))
            self.call = await self._add(
                s, Call(agent_id=self.agent, contact_id=self.contact, direction="web")
            )
            self.campaign = await self._add(s, Campaign(name="x", agent_id=self.agent))
            self.member = await self._add(
                s, CampaignContact(campaign_id=self.campaign, phone_number=phone())
            )
            self.number = await self._add(s, PhoneNumber(e164=phone(), agent_id=self.agent))
        return self

    async def _add(self, session, row) -> str:
        row.workspace_id = self.ws
        session.add(row)
        await session.flush()
        return row.id

    def scope(self):
        return with_scope(self.ws, user_id=self.user)


@pytest.fixture
async def mine():
    return await Side().fill()


@pytest.fixture
async def theirs():
    return await Side().fill()


# --------------------------------------------------------------------------- #
#  No scope
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "statement",
    [
        select(Agent), select(Agent.__table__), select(func.count(Call.id)), select(User),
        select(Workspace), select(Credential), text("SELECT * FROM calls"),
        text('select * from "public"."calls"'), update(Agent).values(name="x"), delete(Agent),
        insert(Job).values(kind="x"), insert(Event).values(type="x"),
    ],
    ids=str,
)
async def test_without_a_scope_nothing_runs(statement):
    assert current.get() is None
    async with session_scope() as session:
        with pytest.raises(ScopeMissing):
            await session.execute(statement)


async def test_without_a_scope_nothing_is_saved():
    with pytest.raises(ScopeMissing):
        async with session_scope() as session:
            session.add(Agent(workspace_id="default", name="x", config={}))


# --------------------------------------------------------------------------- #
#  Reads
# --------------------------------------------------------------------------- #

A2 = aliased(Agent)
_sub = select(Agent.id, Agent.workspace_id).subquery()
_cte = select(Call.id, Call.workspace_id).cte("c")

READS = {
    "entity": select(Agent.workspace_id.label("w"), Agent),
    "alias": select(A2.workspace_id),
    "join": select(Call.workspace_id).join(Agent, Agent.id == Call.agent_id),
    "join pulls the other side": select(Agent.workspace_id).select_from(Call).join(Agent, Agent.id != Call.id),
    "cross join": select(A2.workspace_id).select_from(Agent).join(A2, A2.id != ""),
    "outer join": select(Agent.workspace_id).select_from(Call).outerjoin(Agent, Agent.id != Call.id),
    "subquery": select(_sub.c.workspace_id),
    "cte": select(_cte.c.workspace_id),
    "union": union_all(select(Agent.workspace_id), select(Call.workspace_id)),
    "or": select(Agent.workspace_id).where((Agent.id != "") | (Agent.id == "")),
    "exists": select(Agent.workspace_id).where(select(Call.id).where(Call.id != "").exists()),
    "locking": select(Agent.workspace_id).with_for_update(),
    "workspaces": select(Workspace.id),
}


@pytest.mark.parametrize("name", READS)
async def test_reads_see_one_workspace(mine, theirs, name):
    with mine.scope():
        async with session_scope() as session:
            found = {row[0] for row in await session.execute(READS[name])}
    assert found == {mine.ws}


async def test_counts_and_users_see_one_workspace(mine, theirs):
    with mine.scope():
        async with session_scope() as session:
            assert (await session.execute(select(func.count(Call.id)))).scalar_one() == 1
            assert (await session.execute(select(User.id))).scalars().all() == [mine.user]


async def test_lookups_by_id_miss(mine, theirs):
    with mine.scope():
        async with session_scope() as session:
            assert await session.get(Agent, theirs.agent) is None
            assert await get_scoped(session, Agent, theirs.agent) is None
            with pytest.raises(NotFound):
                await require_scoped(session, Agent, theirs.agent)
            assert (await require_scoped(session, Agent, mine.agent)).id == mine.agent


async def test_a_row_loaded_under_another_scope_is_not_served_from_memory(mine, theirs):
    """``session.get`` answers from the identity map without asking the database."""
    with system_scope("test"):
        async with session_scope() as session:
            assert await locate(session, Agent, theirs.agent)
            with mine.scope():
                assert await session.get(Agent, theirs.agent) is None


@pytest.mark.parametrize("load", [selectinload, joinedload])
async def test_relationships_load_one_workspace(mine, theirs, load):
    """Even when a link to another workspace already exists in the data."""
    async with system_session() as session:
        await session.execute(
            update(CampaignContact)
            .where(CampaignContact.id == theirs.member)
            .values(campaign_id=mine.campaign)
        )
    with mine.scope():
        async with session_scope() as session:
            campaign = (
                await session.execute(select(Campaign).options(load(Campaign.contacts)))
            ).unique().scalar_one()
            assert {m.id for m in campaign.contacts} == {mine.member}


async def test_system_rows_are_invisible_to_tenants(mine):
    async with system_session() as session:
        session.add_all([Event(type="platform"), Job(kind="platform")])
    with mine.scope():
        async with session_scope() as session:
            for model in (Event, Job):
                assert (await session.execute(select(model))).scalars().all() == []


@pytest.mark.parametrize(
    "statement",
    [
        select(Agent.__table__), text("SELECT * FROM calls"), text("SELECT 1 FROM public.calls c"),
        select(Agent).from_statement(text("SELECT * FROM agents")),
        select(Agent.id).where(text("id IN (SELECT id FROM calls)")),
    ],
    ids=str,
)
async def test_sql_the_orm_cannot_filter_is_refused(mine, statement):
    with mine.scope():
        async with session_scope() as session:
            with pytest.raises(UnguardedStatement):
                await session.execute(statement)
            with pytest.raises(UnguardedStatement):
                await (await session.connection()).execute(select(Agent.__table__))


# --------------------------------------------------------------------------- #
#  Writes
# --------------------------------------------------------------------------- #


async def test_bulk_update_and_delete_touch_one_workspace(mine, theirs):
    with mine.scope():
        async with session_scope() as session:
            await session.execute(update(Agent).values(name="changed"))
            await session.execute(update(Agent).where(Agent.id == theirs.agent).values(name="hit"))
            await session.execute(delete(CampaignContact))
    async with system_session() as session:
        assert (await session.get(Agent, mine.agent)).name == "changed"
        assert (await session.get(Agent, theirs.agent)).name == "x"
        assert await session.get(CampaignContact, mine.member) is None
        assert await session.get(CampaignContact, theirs.member) is not None


async def test_new_rows_are_stamped(mine):
    with mine.scope():
        async with session_scope() as session:
            contact = Contact(phone_number=phone())
            session.add(contact)
            await session.flush()
            assert contact.workspace_id == mine.ws


async def test_inserts_naming_another_workspace_are_refused(mine, theirs):
    row = {"id": str(uuid.uuid4()), "name": "x", "config": {}}
    own, foreign = {**row, "workspace_id": mine.ws}, {**row, "workspace_id": theirs.ws}
    with mine.scope():
        for statement, params in (
            (insert(Agent).values(**row), None),  # names none at all
            (insert(Agent).values(**foreign), None),
            (insert(Agent).values([own, foreign]), None),
            (insert(Agent), [own, foreign]),
            (pg_insert(Agent).values(**foreign).on_conflict_do_nothing(), None),
            (pg_insert(Workspace).values(id="w", name="w"), None),
        ):
            async with session_scope() as session:
                with pytest.raises(CrossTenantWrite):
                    await session.execute(statement, params)
        async with session_scope() as session:
            session.add(Agent(workspace_id=theirs.ws, name="x", config={}))
            with pytest.raises(CrossTenantWrite):
                await session.flush()
            session.expunge_all()


async def test_an_upsert_cannot_overwrite_another_workspaces_row(mine, theirs):
    with mine.scope():
        async with session_scope() as session:
            await session.execute(
                pg_insert(Agent)
                .values(id=theirs.agent, name="hit", config={}, workspace_id=mine.ws)
                .on_conflict_do_update(index_elements=["id"], set_={"name": "hit"})
            )
    async with system_session() as session:
        agent = await session.get(Agent, theirs.agent)
        assert (agent.name, agent.workspace_id) == ("x", theirs.ws)


async def test_objects_loaded_elsewhere_cannot_be_written(mine, theirs):
    with system_scope("test"):
        for change in ("rename", "delete", "move"):
            async with session_scope() as session:
                agent = await locate(session, Agent, mine.agent if change == "move" else theirs.agent)
                with mine.scope():
                    if change == "delete":
                        await session.delete(agent)
                    elif change == "move":
                        agent.workspace_id = theirs.ws
                    else:
                        agent.name = "hit"
                    with pytest.raises(CrossTenantWrite):
                        await session.flush()
                await session.rollback()


async def test_a_tenant_cannot_move_rows_or_write_platform_tables(mine, theirs):
    with mine.scope():
        for statement, error in (
            (update(Agent).values(workspace_id=theirs.ws), CrossTenantWrite),
            (pg_insert(SystemFlag).values(key="kill_switch", value={}), CrossTenantWrite),
            (delete(Credential), CrossTenantWrite),
        ):
            async with session_scope() as session:
                with pytest.raises(error):
                    await session.execute(statement)


async def test_references_to_another_workspace_are_refused(mine, theirs):
    """Foreign keys alone accept them: the row exists, just not here."""
    with mine.scope():
        for row in (
            PhoneNumber(e164=phone(), agent_id=theirs.agent),
            Campaign(name="x", agent_id=theirs.agent),
            CampaignContact(campaign_id=theirs.campaign, phone_number=phone()),
            Call(direction="web", contact_id=theirs.contact),  # no foreign key in the schema
            Call(direction="web", contact_id="nowhere"),
        ):
            async with session_scope() as session:
                session.add(row)
                with pytest.raises(CrossTenantReference):
                    await session.flush()
                session.expunge_all()
        async with session_scope() as session:
            for statement in (
                update(PhoneNumber).values(agent_id=theirs.agent),
                insert(Campaign).values(
                    id="c", name="x", agent_id=theirs.agent, workspace_id=mine.ws
                ),
            ):
                with pytest.raises(CrossTenantReference):
                    await session.execute(statement)


# --------------------------------------------------------------------------- #
#  System scope and platform_read
# --------------------------------------------------------------------------- #


async def test_platform_read_reads_everything_and_writes_nothing(mine, theirs):
    with mine.scope():
        async with session_scope() as session:
            with platform_read():
                found = set((await session.execute(select(Agent.workspace_id))).scalars())
                assert {mine.ws, theirs.ws} <= found
                with pytest.raises(CrossTenantWrite):
                    await session.execute(update(Agent).values(name="hit"))
            found = set((await session.execute(select(Agent.workspace_id))).scalars())
            assert found == {mine.ws}
    with pytest.raises(ScopeMissing), platform_read():
        pass


async def test_scoped_lookups_need_a_tenant_and_locate_needs_the_system(mine):
    with system_scope("test"):
        async with session_scope() as session:
            with pytest.raises(ScopeMissing):
                await get_scoped(session, Agent, mine.agent)
    with mine.scope():
        async with session_scope() as session:
            with pytest.raises(ScopeMissing):
                await locate(session, Agent, mine.agent)


# --------------------------------------------------------------------------- #
#  Scope and tasks
# --------------------------------------------------------------------------- #


async def test_concurrent_tasks_keep_their_own_scope(mine, theirs):
    async def look(side) -> None:
        with side.scope():
            for _ in range(5):
                async with session_scope() as session:
                    found = (await session.execute(select(Agent.id))).scalars().all()
                    assert found == [side.agent]
                await asyncio.sleep(0)

    await asyncio.gather(*(look(side) for side in (mine, theirs) * 4))
    assert current.get() is None


async def test_a_spawned_task_keeps_the_scope_it_was_started_in(mine, theirs):
    async def work() -> list[str]:
        await asyncio.sleep(0.01)  # by now the parent has moved on
        async with session_scope() as session:
            return list((await session.execute(select(Agent.id))).scalars())

    with mine.scope():
        task = asyncio.create_task(work())
    with theirs.scope():
        assert await task == [mine.agent]
    with pytest.raises(ScopeMissing):  # started outside any: loud, not unfiltered
        await asyncio.create_task(work())


# --------------------------------------------------------------------------- #
#  Completeness
# --------------------------------------------------------------------------- #

#: ``*_id`` columns of tenant tables that point at no tenant row: ids of other
#: systems, names, and append-only logs that only record an id.
NOT_REFERENCES = {
    "brief_attempts": {"dispatch_id", "sip_call_id", "audit_id"},
    "call_briefs": {"lead_id"},  # leads do not exist yet; C2 adds the table and the entry
    "compliance_audit": {"brief_id", "attempt_id", "call_id"},
    "connector_accounts": {"connector_id", "external_account_id"},
    "events": {"subject_id"},
    "oauth_states": {"connector_id"},
    "pending_confirmations": {"run_id", "connector_id"},
    "phone_numbers": {"outbound_caller_id", "sip_trunk_id", "outbound_trunk_id"},
    "tool_audit": {"user_id", "call_id", "run_id", "connector_id"},
    "tool_policies": {"connector_id"},
    "usage_ledger": {"source_id"},
    "user_profile": {"voice_id", "telegram_chat_id"},
    "users": {"external_id"},
    "vad_sessions": {"agent_id"},  # worker telemetry, never joined
    "workspaces": {"clerk_org_id", "owner_user_id"},  # written in system_scope only
}


def test_every_id_column_is_checked_or_explained():
    for table in _FILTER_COLUMN:
        columns = {c.name for c in Base.metadata.tables[table].c if c.name.endswith("_id")}
        unexplained = columns - {"workspace_id"} - set(REFERENCES[table])
        assert unexplained == NOT_REFERENCES.get(table, set()), (
            f"{table}: add the column to SOFT_REFERENCES in tenancy/guard.py, or explain it here"
        )


def test_child_tables_carry_their_workspace():
    for table in ("campaign_contacts", "vad_chunks", "vad_sessions", "brief_attempts",
                  "webhook_deliveries", "deferred_task_runs"):
        assert not Base.metadata.tables[table].c.workspace_id.nullable


#: Modules that may leave the tenant filter behind, and why.
SYSTEM_SCOPE_USERS = {
    "control_plane/api/deps.py": "sign-in, /admin and the worker's credentials",
    "control_plane/api/internal.py": "finding the call a monitor message is about",
    "control_plane/metering/llm.py": "reads the type to decide who pays; enters no scope",
    "scripts/check_call.py": "operator tool",
    "scripts/claim_default_workspace.py": "operator tool",
    "scripts/make_admin.py": "operator tool",
}


def _sources():
    for top in ("control_plane", "scripts", "worker", "core", "bench"):
        for path in sorted((ROOT / top).rglob("*.py")):
            name = path.relative_to(ROOT).as_posix()
            if not name.startswith("control_plane/tenancy/"):
                yield name, {
                    n.id if isinstance(n, ast.Name) else n.attr if isinstance(n, ast.Attribute)
                    else n.name.rpartition(".")[2]
                    for n in ast.walk(ast.parse(path.read_text()))
                    if isinstance(n, (ast.Name, ast.Attribute, ast.alias))
                }


def test_only_listed_modules_leave_the_tenant_filter():
    """``platform_read`` has its own list, in scripts/lint_bans.py."""
    users = {name for name, names in _sources() if names & {"system_scope", "SystemScope"}}
    assert users == set(SYSTEM_SCOPE_USERS)


def test_nothing_goes_around_the_guarded_session():
    """``make_transient_to_detached`` forges a loaded row, which a flush would then
    update by primary key alone. A second engine would have no guard at all."""
    allowed = {"control_plane/db/session.py", "control_plane/db/migrate.py"}
    banned = {
        "make_transient", "make_transient_to_detached", "create_async_engine", "create_engine",
        "async_sessionmaker", "sessionmaker",
    }
    assert {name for name, names in _sources() if names & banned} <= allowed


async def test_the_application_engine_is_guarded():
    async with engine.connect() as connection:
        with pytest.raises(ScopeMissing):
            await connection.execute(text("SELECT * FROM calls"))
