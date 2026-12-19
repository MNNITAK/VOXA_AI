"""Finding a passage during a call (§11.2 B1). B1 writes the body.

Order: answers asked for a moment ago, a FAQ with a similar question, then words
and meaning together. p95 under 300 ms, so every step has a deadline and a search
that is late counts as not grounded.
"""

from __future__ import annotations

from dataclasses import dataclass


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


async def search(query: str, *, agent_id: str | None, limit: int = 4) -> SearchResult:
    """In the workspace of the current scope: passages of this agent and of all agents."""
    raise NotImplementedError


async def approved_facts(agent_id: str) -> str | None:
    """The agent's approved fact sheet, for its prompt. None when there is none."""
    raise NotImplementedError
