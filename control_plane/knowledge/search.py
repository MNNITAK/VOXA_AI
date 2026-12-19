"""Finding a passage during a call (§11.2 B1).

Order: answers asked for a moment ago, a FAQ with a similar question, then words
and meaning together. p95 under 300 ms, so every step has a deadline and a search
that is late counts as not grounded. Without the embedder, words do it alone.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections import OrderedDict
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Float, and_, case, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import AgentFactSheet, KnowledgeChunk, KnowledgeSource
from control_plane.db.models.base import Vector
from control_plane.db.models.personal import EMBEDDING_DIM
from control_plane.db.session import session_scope
from control_plane.knowledge.embedder import EmbedderUnavailable, get_embedder
from control_plane.knowledge.terms import Term, holds, normal, terms, words_of
from control_plane.tenancy import require_tenant_scope

logger = logging.getLogger(__name__)

#: The whole search. Later than this and the caller has waited too long anyway.
DEADLINE_S = 1.0
#: The share of the question's words, by weight, that a passage must hold.
WORDS_GROUNDED = 0.4
#: Cosine similarity from which multilingual-e5-small means it. It calls
#: unrelated sentences 0.72 to 0.79 alike.
MEANING_GROUNDED = 0.82
_MEANING_ZERO, _MEANING_ONE = 0.74, 0.90
#: Trigram similarity of a FAQ's question.
FAQ_GROUNDED = 0.6
_CANDIDATES = 24

CACHE_TTL_S = 300.0
CACHE_SIZE = 1_000


@dataclass(frozen=True)
class Passage:
    source_id: str
    source_title: str
    heading: str | None
    text: str
    score: float


@dataclass(frozen=True)
class SearchResult:
    passages: tuple[Passage, ...] = ()
    #: False: the agent must not answer from this. It offers to call back.
    grounded: bool = False


#: Key -> (when, result). The key holds the workspace and the state of its
#: sources, so a deleted or refreshed source is never answered from.
_recent: OrderedDict[tuple[Any, ...], tuple[float, SearchResult]] = OrderedDict()


async def search(
    query: str, *, agent_id: str | None, limit: int = 4, also: Sequence[str] = ()
) -> SearchResult:
    """In the workspace of the current scope: passages of this agent and of all agents.

    ``also``: the same question in other words, e.g. in English.
    """
    questions = list(dict.fromkeys(q for q in (normal(x).strip() for x in (query, *also)) if q))
    if not questions:
        return SearchResult()
    # Started first: it takes longest, and the words are looked up meanwhile.
    meaning = asyncio.create_task(_vectors(questions))
    try:
        async with asyncio.timeout(DEADLINE_S), session_scope() as session:
            return await _search(session, questions, meaning, agent_id, limit)
    except TimeoutError:
        logger.warning("a knowledge search took longer than %.1f s", DEADLINE_S)
        return SearchResult()
    finally:
        meaning.cancel()


async def _vectors(questions: list[str]) -> list[list[float]]:
    try:
        return await get_embedder().embed(questions, kind="query")
    except EmbedderUnavailable:
        return []


async def _search(
    session: AsyncSession, questions: list[str], meaning: asyncio.Task[list[list[float]]],
    agent_id: str | None, limit: int,
) -> SearchResult:
    workspace_id = require_tenant_scope().workspace_id
    state = (
        await session.execute(
            select(func.count(KnowledgeSource.id), func.max(KnowledgeSource.updated_at)).where(
                KnowledgeSource.workspace_id == workspace_id
            )
        )
    ).one()
    if not state[0]:
        return SearchResult()
    key = (workspace_id, agent_id, limit, tuple(questions), tuple(state))
    if (hit := _recent.get(key)) and time.monotonic() - hit[0] < CACHE_TTL_S:
        _recent.move_to_end(key)
        return hit[1]

    for_agent = KnowledgeChunk.agent_id.is_(None)
    if agent_id:
        for_agent = or_(for_agent, KnowledgeChunk.agent_id == agent_id)
    where = and_(KnowledgeChunk.workspace_id == workspace_id, for_agent)

    found: dict[str, _Found] = {}
    for question in questions:
        await _by_words(session, where, question, found)
    vectors = await meaning
    for question, vector in zip(questions, vectors, strict=False):
        await _by_meaning(session, where, question, vector, found)

    best = sorted(found.values(), key=lambda f: (f.grounded, f.score), reverse=True)
    result = SearchResult(
        passages=tuple(f.passage() for f in best[:limit] if f.score > 0),
        grounded=bool(best and best[0].grounded),
    )
    if vectors or result.grounded:  # else it may do better once the embedder is back
        _recent[key] = (time.monotonic(), result)
        while len(_recent) > CACHE_SIZE:
            _recent.popitem(last=False)
    return result


_COLUMNS = (
    KnowledgeChunk.id, KnowledgeChunk.source_id, KnowledgeSource.title, KnowledgeChunk.heading,
    KnowledgeChunk.question, KnowledgeChunk.text,
)


class _Found:
    """A passage and how well it fits, whichever way it was found."""

    def __init__(self, row: Any) -> None:
        self.row = row
        self._holds = words_of(" ".join(filter(None, (row.title, row.heading, row.question, row.text))))
        self.words = self.faq = self.cosine = 0.0

    def holds(self, asked: list[Term]) -> set[Term]:
        return {term for term in asked if holds(term, self._holds)}

    def fits(self, asked: list[Term]) -> bool:
        """It has every number of the question, and the word that goes with it.

        "Fee for class 9" reads much like "fee for class 10", in words and in
        meaning, and is no answer to it. Nor are "10 bus routes"."""
        for at, term in enumerate(asked):
            if not term.number:
                continue
            beside = [t for t in (*asked[:at][-1:], *asked[at + 1:][:1]) if not t.generic and not t.number][:1]
            if not all(holds(t, self._holds) for t in (term, *beside)):
                return False
        return True

    @property
    def grounded(self) -> bool:
        return self.words >= WORDS_GROUNDED or self.faq >= FAQ_GROUNDED or self.cosine >= MEANING_GROUNDED

    @property
    def score(self) -> float:
        meaning = min(max((self.cosine - _MEANING_ZERO) / (_MEANING_ONE - _MEANING_ZERO), 0.0), 1.0)
        return round(1 - (1 - self.words) * (1 - meaning) * (1 - min(self.faq, 1.0) / 2), 4)

    def passage(self) -> Passage:
        row = self.row
        text = f"Q: {row.question}\nA: {row.text}" if row.question else row.text
        return Passage(row.source_id, row.title, row.heading, text, self.score)


async def _by_words(session: AsyncSession, where: Any, question: str, found: dict[str, _Found]) -> None:
    asked = terms(question)
    alike = func.coalesce(func.similarity(KnowledgeChunk.question, question), 0.0)
    queries = [func.to_tsquery("simple", term.tsquery) for term in asked]
    matches = [KnowledgeChunk.tsv.op("@@")(q) for q in queries]
    total, *having = (
        await session.execute(
            select(func.count(), *(func.count().filter(m) for m in matches))
            .select_from(KnowledgeChunk).where(where)
        )
    ).one()
    if not total:
        return
    weights = [_weight(term, total, n) for term, n in zip(asked, having, strict=True)]
    coverage = sum((case((m, w), else_=0.0) for m, w in zip(matches, weights, strict=True)), start=cast(0.0, Float))
    rows = await session.execute(
        select(*_COLUMNS, alike.label("alike"))
        .join(KnowledgeSource, KnowledgeSource.id == KnowledgeChunk.source_id)
        .where(where, or_(*matches, alike >= FAQ_GROUNDED / 2))
        .order_by((coverage + alike).desc(), KnowledgeChunk.source_id, KnowledgeChunk.seq)
        .limit(_CANDIDATES)
    )
    for row in rows:
        entry = found.setdefault(row.id, _Found(row))
        fits, held = entry.fits(asked), entry.holds(asked)
        if weights:
            share = sum(w for term, w in zip(asked, weights, strict=True) if term in held) / sum(weights)
            entry.words = max(entry.words, share if fits else share / 2)
        if fits:
            entry.faq = max(entry.faq, float(row.alike))


def _weight(term: Term, total: int, having: int) -> float:
    """Rare words count most, and one that no passage has counts more than any."""
    return math.log(1 + total / (having + 0.5)) * (0.3 if term.generic else 1.0)


async def _by_meaning(
    session: AsyncSession, where: Any, question: str, vector: list[float], found: dict[str, _Found]
) -> None:
    asked = terms(question)
    distance = KnowledgeChunk.embedding.op("<=>", return_type=Float)(cast(vector, Vector(EMBEDDING_DIM)))
    rows = await session.execute(
        select(*_COLUMNS, distance.label("distance"))
        .join(KnowledgeSource, KnowledgeSource.id == KnowledgeChunk.source_id)
        .where(where, KnowledgeChunk.embedding.is_not(None))
        # "+ 0" keeps it off the HNSW index, which looks at the nearest passages of
        # all workspaces and would often find none of this one. A workspace is small.
        .order_by(distance + 0.0)
        .limit(8)
    )
    for row in rows:
        entry = found.setdefault(row.id, _Found(row))
        cosine = 1 - float(row.distance)
        entry.cosine = max(entry.cosine, cosine if entry.fits(asked) else min(cosine, _MEANING_ZERO))


async def approved_facts(session: AsyncSession, agent_id: str) -> str | None:
    """The agent's approved fact sheet, for its prompt. None when there is none."""
    found = await session.execute(
        select(AgentFactSheet.approved).where(
            AgentFactSheet.workspace_id == require_tenant_scope().workspace_id,
            AgentFactSheet.agent_id == agent_id,
        )
    )
    return (found.scalar_one_or_none() or "").strip() or None
