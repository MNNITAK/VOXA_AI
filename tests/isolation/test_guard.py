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
from sqlalchemy import delete, exists, extract, false, func, insert, literal_column, or_, select, text, true, union_all, update
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import aliased, joinedload, load_only, relationship, selectinload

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
    Note,
    PhoneNumber,
    PinAttempt,
    PlatformDnc,
    RateLimit,
    SystemFlag,
    User,
    Workspace,
)
from control_plane.db.session import engine, session_scope
from control_plane.main import conflict
from control_plane.tenancy import current, system_scope, with_scope
from control_plane.tenancy.guard import (
    _FILTER_COLUMN,
    REFERENCES,
    CrossTenantReference,
    CrossTenantWrite,
    UnguardedStatement,
)
from control_plane.tenancy.platform import platform_read
from control_plane.tenancy.queries import NotFound, get_scoped, locate, require_scoped, tenant_key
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
                User(id=self.user, external_id=self.user),
                Workspace(id=self.ws, name=self.ws, owner_user_id=self.user),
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


T, C = Agent.__table__, Call.__table__
_raw = text("is_active OR name = 'nope'")
_mine = Agent.workspace_id  # compared with the caller's own workspace below

#: Constructs that could make a filter that is there mean nothing. Built from
#: ``(mine, theirs)``.
REFUSED = {
    "text or": lambda m, t: select(Agent.id).where(_raw),
    "text or beside the filter": lambda m, t: select(Agent.id).where(_mine == m.ws).where(_raw),
    "text in parentheses": lambda m, t: select(Agent.id).where(text("(is_active OR true)")),
    "text in a join": lambda m, t: select(Agent.id).join(Call, text("true OR calls.id = ''")),
    "text in order by": lambda m, t: select(Agent.id).order_by(text("(SELECT 1)")),
    "literal_column": lambda m, t: select(Agent.id).where(literal_column("true OR is_active")),
    "op('OR')": lambda m, t: select(Agent.id).where((Agent.name == "x").op("OR")(true())),
    "comment operator": lambda m, t: select(Agent.id).where((Agent.name == "x").op("= ''--")("")),
    "text in update": lambda m, t: update(Agent).where(_raw).values(name="hit"),
    "text in delete": lambda m, t: delete(CampaignContact).where(text("status = '' OR true")),
    "text in an upsert": lambda m, t: pg_insert(Agent)
    .values(id=t.agent, name="x", config={}, workspace_id=m.ws)
    .on_conflict_do_update(index_elements=["id"], set_={"name": "hit"}, where=text("true OR true")),
    "full join": lambda m, t: select(Agent.id).select_from(Credential).join(Agent, false(), full=True),
    "insert in a cte": lambda m, t: select(
        insert(Contact).values(id="c", phone_number=phone(), workspace_id=t.ws)
        .returning(Contact.id).cte("w").c.id
    ),
    "update as, in a cte": lambda m, t: select(
        update(c := aliased(Contact)).values(name="hit").returning(c.id).cte("w").c.id
    ),
    # The outer query's own filter must not vouch for the Core table's.
    "core table in a cte": lambda m, t: select(Agent.id, (c := select(T.c.workspace_id).cte()).c[0])
    .join(c, true()).where(_mine == m.ws),
    "core alias in a subquery": lambda m, t: select(
        Agent.id, select(func.max(T.alias("agents").c.id)).scalar_subquery()
    ).where(_mine == m.ws),
    "core table, filter in an or": lambda m, t: select(
        Agent.id, select(func.max(C.c.id)).where((C.c.workspace_id == m.ws) | true()).scalar_subquery()
    ),
    "core table, filter negated": lambda m, t: select(
        Agent.id, select(func.max(C.c.id)).where(~(C.c.workspace_id == m.ws).self_group()).scalar_subquery()
    ),
    "core table, filter on an outer join": lambda m, t: select(
        Agent.id,
        select(func.max(C.c.id))
        .select_from(C.outerjoin(Credential.__table__, C.c.workspace_id == m.ws)).scalar_subquery(),
    ),
    "database-qualified name": lambda m, t: text(f"SELECT * FROM {engine.url.database}.public.agents"),
}


@pytest.mark.parametrize("name", REFUSED)
async def test_constructs_that_could_defeat_the_filter_are_refused(mine, theirs, name):
    with mine.scope():
        with pytest.raises((UnguardedStatement, CrossTenantWrite)):
            async with session_scope() as session:
                await session.execute(REFUSED[name](mine, theirs))
    async with system_session() as session:
        assert (await session.get(Agent, theirs.agent)).name == "x"
        assert await session.get(CampaignContact, theirs.member) is not None


async def test_a_database_qualified_name_is_recognised(mine):
    with mine.scope():
        async with engine.connect() as connection:
            with pytest.raises(UnguardedStatement):
                await connection.exec_driver_sql(
                    f"SELECT * FROM {engine.url.database}.public.agents"
                )


async def test_a_user_who_does_not_own_the_workspace_is_not_its_user(mine, theirs):
    with with_scope(mine.ws, user_id=theirs.user):
        async with session_scope() as session:
            assert (await session.execute(select(User.id))).scalars().all() == []
    for scope in (with_scope(mine.ws, user_id=theirs.user), with_scope(mine.ws)):
        with scope, pytest.raises(CrossTenantReference):
            async with session_scope() as session:
                session.add(Note(body="x", user_id=theirs.user))


@pytest.mark.parametrize("model", [PlatformDnc, PinAttempt, RateLimit])
async def test_platform_tables_about_tenants_are_closed_to_tenants(mine, model):
    with mine.scope():
        async with session_scope() as session:
            for door in (platform_read(), system_scope("test")):
                with door:
                    await session.execute(select(model))
            with pytest.raises(CrossTenantWrite):
                await session.execute(select(model))


_seconds = func.avg(extract("epoch", Call.ended_at - Call.started_at))
_median = func.percentile_disc(0.5).within_group(Call.created_at)
_ordered = func.array_agg(aggregate_order_by(Call.id, Call.created_at))
_grouped = select(Agent.name.label("n"), func.count(Agent.id).label("calls"))


@pytest.mark.parametrize(
    "refused,hint,accepted",
    [
        (select(_seconds), "select_from(Model)", select(_seconds).select_from(Call)),
        (select(_median), "select_from(Model)", select(_median).select_from(Call)),
        (select(_ordered), "select_from(Model)", select(_ordered).select_from(Call)),
        (
            select(exists().where(Call.id != "")), "select(select(Model.id)",
            select(select(Call.id).where(Call.id != "").exists()),
        ),
        (
            _grouped.group_by("n").order_by("n", "calls"), "rename it",
            select(Agent.name.label("n"), func.count(Agent.id).label("call_count"))
            .group_by("n").order_by("n", "call_count"),
        ),
        (
            select(Campaign).options(
                joinedload(Campaign.calls).joinedload(Call.agent, innerjoin=True)
            ), "leave innerjoin out",
            select(Campaign).options(joinedload(Campaign.calls).joinedload(Call.agent)),
        ),
    ],
    ids=["extract", "percentile", "array_agg", "exists", "label", "innerjoin"],
)
async def test_a_harmless_refusal_names_the_form_that_works(mine, refused, hint, accepted):
    with mine.scope():
        async with session_scope() as session:
            with pytest.raises(UnguardedStatement) as error:
                await session.execute(refused)
            assert hint in str(error.value)
            result = await session.execute(accepted)
            (result.unique() if hint == "leave innerjoin out" else result).all()


async def test_is_distinct_from_is_an_ordinary_condition(mine, theirs):
    with mine.scope():
        async with session_scope() as session:
            for condition in (
                Call.status.is_distinct_from("zz"),
                or_(Call.status.is_not_distinct_from("zz"), Call.id != ""),
            ):
                found = await session.execute(select(Call.id).where(condition))
                assert found.scalars().all() == [mine.call]
            await session.execute(
                update(Call).where(Call.status.is_distinct_from("zz")).values(outcome="x")
            )
    async with system_session() as session:
        assert (await session.get(Call, theirs.call)).outcome == "unknown"


async def test_a_loaded_user_is_not_written_from_a_workspace_they_do_not_own(mine, theirs):
    with system_scope("test"):
        for delete_it in (False, True):
            async with session_scope() as session:
                user = await locate(session, User, theirs.user)
                with with_scope(mine.ws, user_id=theirs.user):
                    if delete_it:
                        await session.delete(user)
                    else:
                        user.name = "hit"
                    with pytest.raises(CrossTenantReference):
                        await session.flush()
                await session.rollback()
    with mine.scope():  # one's own is fine
        async with session_scope() as session:
            (await session.get(User, mine.user)).name = "me"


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


async def test_references_are_checked_however_they_are_set(mine, theirs):
    async with system_session() as session:
        e164 = (await session.get(PhoneNumber, mine.number)).e164
    row = {"id": str(uuid.uuid4()), "e164": e164, "workspace_id": mine.ws, "agent_id": mine.agent}
    upsert = pg_insert(PhoneNumber).values(**row)
    foreign = {"agent_id": theirs.agent}
    with mine.scope():
        for statement, params in (
            (update(PhoneNumber), foreign),
            (update(PhoneNumber).ordered_values((PhoneNumber.agent_id, theirs.agent)), None),
            (upsert.on_conflict_do_update(index_elements=["e164"], set_=foreign), None),
            (upsert.on_conflict_do_update(index_elements=["e164"], set_={PhoneNumber.agent_id: theirs.agent}), None),
        ):
            with pytest.raises(CrossTenantReference):
                async with session_scope() as session:
                    await session.execute(statement, params)
        async with session_scope() as session:  # ``excluded`` repeats a checked value
            await session.execute(upsert.on_conflict_do_update(
                index_elements=["e164"], set_={"agent_id": upsert.excluded.agent_id}
            ))
    async with system_session() as session:
        assert (await session.get(PhoneNumber, mine.number)).agent_id == mine.agent


async def test_a_link_filled_in_by_the_flush_is_checked(mine, theirs):
    """A relationship sets its column after ``before_flush``, and without a
    backref the other row is not touched."""
    Call.other_agent = relationship(Agent, foreign_keys=[Call.agent_id], overlaps="agent,calls")
    try:
        with system_scope("test"):
            for new in (True, False):
                async with session_scope() as session:
                    agent = await locate(session, Agent, theirs.agent)
                    call = Call(direction="web") if new else await locate(session, Call, mine.call)
                    if not new:
                        await session.refresh(call, ["other_agent"])
                    with mine.scope():
                        call.other_agent = agent
                        session.add(call)
                        with pytest.raises(CrossTenantReference):
                            await session.flush()
                    await session.rollback()
    finally:
        del Call.__mapper__._props["other_agent"]
        type.__delattr__(Call, "other_agent")


async def test_an_attribute_cannot_be_a_query(mine, theirs):
    """A flush writes by primary key and gets no criteria."""
    for value in (
        select(func.max(Contact.call_count) + 1).scalar_subquery(),
        select(func.count(T.c.id)).scalar_subquery(),
    ):
        with mine.scope(), pytest.raises(UnguardedStatement):
            async with session_scope() as session:
                session.add(Contact(phone_number=phone(), call_count=value))
    with mine.scope():  # arithmetic on the row itself is fine
        async with session_scope() as session:
            contact = await require_scoped(session, Contact, mine.contact)
            contact.call_count = Contact.call_count + 1


async def test_workspace_id_is_compared_with_the_stored_one(mine, theirs):
    """Not loaded, or expired, must not read as unchanged."""
    with system_scope("test"):
        for options in ([load_only(Agent.name)], []):
            async with session_scope() as session:
                stmt = select(Agent).where(Agent.id == theirs.agent).options(*options)
                agent = (await session.execute(stmt)).scalar_one()
                if not options:
                    session.expire(agent)
                with mine.scope():
                    agent.workspace_id = mine.ws
                    with pytest.raises(CrossTenantWrite):
                        await session.flush()
                await session.rollback()


async def test_a_tenant_cannot_promote_itself(mine):
    with mine.scope():
        for model, obj_id, field, value in (
            (User, mine.user, "is_platform_admin", True),
            (Workspace, mine.ws, "trust_level", "approved"),
        ):
            async with session_scope() as session:
                setattr(await session.get(model, obj_id), field, value)
                with pytest.raises(CrossTenantWrite):
                    await session.flush()
                await session.rollback()
            with pytest.raises(CrossTenantWrite):
                async with session_scope() as session:
                    await session.execute(update(model).values(**{field: value}))


async def test_job_keys_belong_to_a_workspace(mine, theirs):
    """The column is unique across the platform: a bare key could block or
    probe for another workspace's job."""
    for side in (mine, theirs):
        with side.scope():
            async with session_scope() as session:
                session.add(Job(kind="x", idempotency_key=tenant_key("same")))
            async with session_scope() as session:
                assert (await session.execute(select(func.count(Job.id)))).scalar_one() == 1
            with pytest.raises(CrossTenantWrite):
                async with session_scope() as session:
                    session.add(Job(kind="x", idempotency_key="bare"))
            with pytest.raises(CrossTenantWrite):
                async with session_scope() as session:
                    await session.execute(
                        insert(Job).values(kind="x", workspace_id=side.ws, idempotency_key="bare")
                    )


async def test_an_unexpected_duplicate_answers_409_without_details():
    cause = Exception("Key (idempotency_key)=(secret) already exists")
    cause.sqlstate = "23505"
    answer = await conflict(None, IntegrityError("INSERT", {"k": "secret"}, cause))
    assert answer.status_code == 409
    assert b"secret" not in answer.body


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


async def test_pending_rows_are_saved_as_the_tenants_inside_platform_read(mine, theirs):
    """The read flushes what is pending; that write is not the platform's."""
    for agent, fails in ((mine.agent, False), (theirs.agent, True)):
        with mine.scope():
            async with session_scope() as session:
                session.add(PhoneNumber(e164=phone(), agent_id=agent))
                with platform_read():
                    if fails:
                        with pytest.raises(CrossTenantReference):
                            await session.execute(select(Call.id))
                        session.expunge_all()
                    else:
                        assert len((await session.execute(select(Call.id))).all()) > 1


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
                  "webhook_deliveries", "deferred_task_runs", "lead_score_history",
                  "followup_runs", "knowledge_chunks", "sim_results"):
        assert not Base.metadata.tables[table].c.workspace_id.nullable


#: Modules that may leave the tenant filter behind, and why.
SYSTEM_SCOPE_USERS = {
    "control_plane/api/deps.py": "sign-in, /admin and the worker's credentials",
    "control_plane/api/hooks.py": "finding the account a signed provider message is about",
    "control_plane/api/internal.py": "finding the call a monitor message is about",
    "control_plane/api/monitor.py": "whether a stream's account is still active",
    "control_plane/compliance/suppression.py": "an opt-out stops every workspace's calls to a number",
    "control_plane/connectors/executor.py": "finding the call a tool request is about",
    "control_plane/events/dispatcher.py": "events of every workspace; each is fanned out in its own scope",
    "control_plane/events/receipts.py": "receipts of incoming webhooks belong to the platform",
    "control_plane/events/retention.py": "deletes old events of every workspace",
    "control_plane/events/webhooks.py": "claiming the due deliveries of every workspace",
    "control_plane/jobs/queue.py": "claiming and updating jobs of every workspace",
    "control_plane/jobs/runner.py": "jobs that belong to no workspace",
    "control_plane/scheduler/claim.py": "finding due briefs, and whose turn it is",
    "control_plane/scheduler/reconciler.py": "finding calls nobody reports on any more",
    "control_plane/scheduler/recurrence.py": "finding series with an occurrence near",
    "control_plane/metering/lines.py": "counting live calls",
    "control_plane/metering/llm.py": "reads the type to decide who pays; enters no scope",
    "control_plane/metering/brakes.py": "the kill switch and the last hour's spending are the platform's",
    "control_plane/metering/probes.py": "admin tests are the platform's own spending",
    "control_plane/metering/pools.py": "a global pool is the total of every workspace",
    "control_plane/services/live_events.py": "whose event a notification names",
    "control_plane/security/pin.py": "wrong PINs of one user, whichever call they were on",
    "control_plane/security/ratelimit.py": "counters belong to no workspace",
    "control_plane/services/plans.py": "whether the workspace's owner is an admin",
    "control_plane/services/routing.py": "whose phone is calling is not known before it is found",
    "control_plane/services/selftest.py": "heartbeats and the route of a call belong to the platform",
    "control_plane/verification/service.py": "a phone number that another account has verified or claims",
    "scripts/check_call.py": "operator tool",
    "scripts/claim_default_workspace.py": "operator tool",
    "scripts/make_admin.py": "operator tool",
    "scripts/inbound_number.py": "operator tool",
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
