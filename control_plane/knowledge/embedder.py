"""Text to vectors (§11.2 B1): the client of the ``embedder`` service.

The service's contract: ``POST {EMBEDDER_URL}/embed`` with
``{"texts": [...], "kind": "query" | "passage"}`` answers
``{"model": "...", "vectors": [[384 floats], ...]}`` in the same order, each of
length 1. ``GET /healthz`` answers 200 once the model is loaded. At most 64 texts
per request. The model is ``multilingual-e5-small``; the service adds its
``query:``/``passage:`` prefixes.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Sequence
from typing import Literal, Protocol

import httpx

from control_plane.db.models.personal import EMBEDDING_DIM
from core.config.settings import get_settings

logger = logging.getLogger(__name__)

MAX_BATCH = 64
#: For a batch of passages, which nobody is waiting for.
PASSAGE_TIMEOUT_S = 60.0
#: When it is away, questions go without it this long instead of each waiting in vain.
REST_S = 20.0
#: Being late now and then is no reason to rest.
LATE_LIMIT = 3


class EmbedderUnavailable(Exception):
    """Away or too slow. A search goes on by words alone; a job tries again."""


class Embedder(Protocol):
    async def embed(self, texts: Sequence[str], *, kind: Literal["query", "passage"]) -> list[list[float]]:
        """One vector of :data:`EMBEDDING_DIM` numbers per text. Raises :class:`EmbedderUnavailable`."""
        ...


class HttpEmbedder:
    """A new connection each time: the service is next door."""

    def __init__(self, url: str, *, query_timeout_s: float) -> None:
        self.url = url.rstrip("/")
        self.query_timeout_s = query_timeout_s
        self._rest_until = 0.0
        self._failures = 0

    async def embed(self, texts: Sequence[str], *, kind: Literal["query", "passage"]) -> list[list[float]]:
        if not texts:
            return []
        query = kind == "query"
        if query and time.monotonic() < self._rest_until:
            raise EmbedderUnavailable("it did not answer a moment ago")
        timeout = self.query_timeout_s if query else PASSAGE_TIMEOUT_S
        try:
            # Around everything, the name lookup too, which httpx does not limit.
            async with (
                asyncio.timeout(timeout),
                # Reading the certificates takes longer than the request.
                httpx.AsyncClient(trust_env=False, timeout=timeout, verify=self.url.startswith("https:")) as client,
            ):
                response = await client.post(f"{self.url}/embed", json={"texts": list(texts), "kind": kind})
                response.raise_for_status()
                vectors = response.json()["vectors"]
            if len(vectors) != len(texts) or any(len(v) != EMBEDDING_DIM for v in vectors):
                raise ValueError("not the vectors that were asked for")
        except (TimeoutError, httpx.HTTPError, OSError, ValueError, KeyError, TypeError) as exc:
            if query:
                late = isinstance(exc, (TimeoutError, httpx.TimeoutException))
                self._failures += 1 if late else LATE_LIMIT
                if self._failures >= LATE_LIMIT:
                    self._rest_until = time.monotonic() + REST_S
            logger.info("the embedder did not answer: %s", type(exc).__name__)
            raise EmbedderUnavailable(type(exc).__name__) from None
        self._failures = 0
        return vectors


_client: HttpEmbedder | None = None


def get_embedder() -> Embedder:
    """The one configured by ``EMBEDDER_URL``."""
    global _client
    settings = get_settings()
    if not settings.embedder_url:
        raise EmbedderUnavailable("EMBEDDER_URL is empty")
    timeout = settings.embedder_timeout_ms / 1000
    if _client is None or (_client.url, _client.query_timeout_s) != (settings.embedder_url.rstrip("/"), timeout):
        _client = HttpEmbedder(settings.embedder_url, query_timeout_s=timeout)
    return _client


__all__ = ["EMBEDDING_DIM", "MAX_BATCH", "Embedder", "EmbedderUnavailable", "HttpEmbedder", "get_embedder"]
