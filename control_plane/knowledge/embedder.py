"""Text to vectors (§11.2 B1). B1 writes the client and the ``embedder`` service.

The service's contract: ``POST {EMBEDDER_URL}/embed`` with
``{"texts": [...], "kind": "query" | "passage"}`` answers
``{"model": "...", "vectors": [[384 floats], ...]}`` in the same order, each of
length 1. ``GET /healthz`` answers 200 once the model is loaded. At most 64 texts
per request. The model is ``multilingual-e5-small``; the service adds its
``query:``/``passage:`` prefixes.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Literal, Protocol

from control_plane.db.models.personal import EMBEDDING_DIM

MAX_BATCH = 64


class EmbedderUnavailable(Exception):
    """Away or too slow. A search goes on by words alone; a job tries again."""


class Embedder(Protocol):
    async def embed(self, texts: Sequence[str], *, kind: Literal["query", "passage"]) -> list[list[float]]:
        """One vector of :data:`EMBEDDING_DIM` numbers per text. Raises :class:`EmbedderUnavailable`."""
        ...


def get_embedder() -> Embedder:
    """The one configured by ``EMBEDDER_URL``. Until B1 builds it there is none."""
    raise EmbedderUnavailable("there is no embedder yet")


__all__ = ["EMBEDDING_DIM", "MAX_BATCH", "Embedder", "EmbedderUnavailable", "get_embedder"]
