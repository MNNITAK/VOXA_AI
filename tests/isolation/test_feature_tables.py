"""Leads, knowledge and quality checks below the API: each workspace sees its own.

The routes come with the features; these tables must be safe before that.
"""

from __future__ import annotations

import pytest
from sqlalchemy import delete, func, select, update

from control_plane.db.models import (
    Agent,
    AgentFactSheet,
    CallBrief,
    Contact,
    FollowUpRun,
    KnowledgeChunk,
    KnowledgeSource,
    Lead,
    LeadPolicy,
    LeadScoreHistory,
    SimResult,
    SimRun,
)
from control_plane.db.session import session_scope
from control_plane.tenancy.guard import CrossTenantReference
from tests.isolation.registry import phone

MODELS = (
    Lead, LeadScoreHistory, FollowUpRun, LeadPolicy, KnowledgeSource, KnowledgeChunk,
    AgentFactSheet, SimRun, SimResult,
)


async def _fill(client) -> dict[str, str]:
    """One row of each, all linked, written as the client's own workspace."""
    ids: dict[str, str] = {}

    async def add(session, row):
        session.add(row)
        await session.flush()
        ids[type(row).__name__] = row.id
        return row.id

    with client.scope():
        async with session_scope() as s:
            agent = await add(s, Agent(name="x", config={}))
            contact = await add(s, Contact(phone_number=phone()))
            lead = await add(s, Lead(contact_id=contact, agent_id=agent))
            await add(s, LeadScoreHistory(lead_id=lead, score=70, temperature="hot", why="asked the price"))
            await add(s, FollowUpRun(lead_id=lead, rule="hot_recall", step=0))
            await add(s, LeadPolicy())
            source = await add(s, KnowledgeSource(agent_id=agent, kind="faq", title="x"))
            await add(s, KnowledgeChunk(source_id=source, agent_id=agent, seq=0, text="open at nine"))
            await add(s, AgentFactSheet(agent_id=agent))
            run = await add(s, SimRun(agent_id=agent, agent_version=1, total=1))
            await add(s, SimResult(run_id=run, seq=0, persona="hesitant", verdict="passed"))
    return ids


@pytest.fixture
def scoped(a, b):
    from control_plane.tenancy import with_scope

    for client in (a, b):
        client.scope = lambda c=client: with_scope(c.workspace_id, user_id=c.user_id)
    return a, b


async def test_reads_and_writes_stay_at_home(scoped):
    a, b = scoped
    await _fill(a)
    mine = await _fill(b)
    with b.scope():
        for model in MODELS:
            async with session_scope() as session:
                found = (await session.execute(select(model.id))).scalars().all()
                assert found == [mine[model.__name__]], model
                changed = await session.execute(update(model).values(id=model.id))
                assert changed.rowcount == 1, model
        async with session_scope() as session:
            for model in reversed(MODELS):
                await session.execute(delete(model))
    with a.scope():
        async with session_scope() as session:
            for model in MODELS:
                assert (await session.execute(select(func.count(model.id)))).scalar_one() == 1, model


@pytest.mark.parametrize(
    "make",
    [
        lambda t: Lead(contact_id=t["Contact"]),
        lambda t: LeadScoreHistory(lead_id=t["Lead"], score=1, temperature="cold", why=""),
        lambda t: FollowUpRun(lead_id=t["Lead"], rule="hot_recall", step=1),
        lambda t: KnowledgeSource(agent_id=t["Agent"], kind="faq", title="x"),
        lambda t: KnowledgeChunk(source_id=t["KnowledgeSource"], seq=1, text="x"),
        lambda t: AgentFactSheet(agent_id=t["Agent"]),
        lambda t: SimRun(agent_id=t["Agent"], agent_version=1, total=1),
        lambda t: SimResult(run_id=t["SimRun"], seq=1, persona="x", verdict="passed"),
        lambda t: CallBrief(
            kind="callback", status="draft", spec={}, target_phone=phone(), lead_id=t["Lead"],
        ),
    ],
)
async def test_another_workspaces_row_cannot_be_linked(scoped, make):
    a, b = scoped
    theirs = await _fill(a)
    with b.scope(), pytest.raises(CrossTenantReference):
        async with session_scope() as session:
            session.add(make(theirs))
            await session.flush()


async def test_a_passage_is_found_by_words_and_by_a_similar_question(scoped):
    """The generated column and the trigram index do what B1 will ask of them."""
    a, _ = scoped
    ids = await _fill(a)
    with a.scope():
        async with session_scope() as session:
            session.add(
                KnowledgeChunk(
                    source_id=ids["KnowledgeSource"], seq=1, question="What are your timings?",
                    text="We are open from nine to six.", embedding=[0.0] * 383 + [1.0],
                )
            )
            await session.flush()
            words = KnowledgeChunk.tsv.op("@@")(func.websearch_to_tsquery("simple", "timings open"))
            alike = func.similarity(KnowledgeChunk.question, "what your timing") > 0.3
            for where in (words, alike):
                assert (await session.execute(select(KnowledgeChunk.seq).where(where))).scalars().all() == [1]
