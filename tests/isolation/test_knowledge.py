"""One workspace's text is never found by another, whichever way it is asked for."""

from __future__ import annotations

import pytest

from control_plane.knowledge import embedder, search
from control_plane.tenancy import with_scope
from tests.isolation.registry import API, CANARY, create_agent
from tests.knowledge_kit import read_everything

K = f"{API}/knowledge"
TEXT = f"The {CANARY} fee for class 10 is Rs 45,750 per year."


class Same:
    """Everything means the same, so only the workspace keeps two texts apart."""

    async def embed(self, texts, *, kind):
        return [[1.0, *[0.0] * 383] for _ in texts]


@pytest.fixture(params=[True, False], ids=["embedder", "words"])
def _meaning(request, monkeypatch):
    def get():
        if not request.param:
            raise embedder.EmbedderUnavailable("none")
        return Same()

    for module in ("search", "ingest"):
        monkeypatch.setattr(f"control_plane.knowledge.{module}.get_embedder", get)


async def _fill(client, text=TEXT, **form) -> str:
    added = await client.post(f"{K}/sources/file", files={"file": ("a.txt", text.encode())}, data=form)
    assert added.status_code == 202, added.text
    faq = {"title": text, "items": [{"question": "What is the fee for class 10?", "answer": text}]}
    assert (await client.post(f"{K}/sources/faq", json=faq)).status_code == 202
    await read_everything()
    return added.json()["id"]


async def test_a_search_finds_only_our_own(a, b, _meaning):
    agent = await create_agent(a)
    await _fill(a)
    await _fill(a, agent_id=agent)
    question = {"query": f"{CANARY} fee for class 10", "limit": 10}
    assert CANARY in (await a.post(f"{K}/search", json=question)).text
    assert (await b.post(f"{K}/search", json=question)).json() == {"grounded": False, "passages": []}

    await _fill(b, "Our class 10 fee is Rs 900.")
    answer = await b.post(f"{K}/search", json=question)
    assert answer.json()["passages"] and CANARY not in answer.text and "45,750" not in answer.text
    # Below the API too, where a call's agent id comes from its row.
    with with_scope(b.workspace_id):
        found = await search.search(question["query"], agent_id=agent, limit=10)
    assert found.passages and not any("45,750" in p.text for p in found.passages)


async def test_another_users_agent_cannot_be_given_a_source_or_asked_for(a, b):
    theirs = await create_agent(a)
    files = {"file": ("a.txt", b"some text")}
    answers = [
        await b.post(f"{K}/sources/file", files=files, data={"agent_id": theirs}),
        await b.post(f"{K}/sources/url", json={"url": "https://x.example", "agent_id": theirs}),
        await b.post(f"{K}/sources/faq", json={"items": [{"question": "q", "answer": "a"}], "agent_id": theirs}),
        await b.post(f"{K}/sources/sample", json={"agent_id": theirs}),
        await b.post(f"{K}/search", json={"query": "q", "agent_id": theirs}),
        await b.get(f"{K}/sources?agent_id={theirs}"),
    ]
    assert [r.status_code for r in answers] == [404] * 6
    assert (await b.get(f"{K}/sources")).json() == []
