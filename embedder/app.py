"""The embedder service. Its contract is in ``control_plane/knowledge/embedder.py``.

One thread does the work, and questions go first: a brochure being read in the
background holds up a caller's question by one passage at most.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Literal

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

from embedder.model import NAME, Model, ensure_files

logger = logging.getLogger("embedder")

Kind = Literal["query", "passage"]
Embed = Callable[[str, Kind], list[float]]
#: Waiting texts. More than this and the caller is better off without us.
MAX_WAITING = 512
RETRY_S = 30.0


class EmbedIn(BaseModel):
    texts: list[Annotated[str, Field(max_length=8_000)]] = Field(min_length=1, max_length=64)
    kind: Kind


class EmbedOut(BaseModel):
    model: str
    vectors: list[list[float]]


def load() -> Embed:
    directory = Path(os.environ.get("EMBEDDER_MODEL_DIR") or "/models")
    ensure_files(directory)
    model = Model(directory)
    model.embed("ready", "query")
    return model.embed


class Line:
    """Texts waiting for the one thread, questions before passages."""

    def __init__(self) -> None:
        self.embed: Embed | None = None
        self._waiting: asyncio.PriorityQueue = asyncio.PriorityQueue(MAX_WAITING)
        self._order = itertools.count()

    async def run(self, loader: Callable[[], Embed]) -> None:
        while self.embed is None:
            try:
                self.embed = await asyncio.to_thread(loader)
            except Exception:  # noqa: BLE001 - usually the download; calls go on by words
                logger.exception("the model could not be loaded, trying again in %d s", RETRY_S)
                await asyncio.sleep(RETRY_S)
        while True:
            _, _, text, kind, answer = await self._waiting.get()
            if answer.cancelled():  # whoever asked has given up
                continue
            try:
                vector = await asyncio.to_thread(self.embed, text, kind)
            except Exception as exc:  # noqa: BLE001
                if not answer.done():
                    answer.set_exception(exc)
            else:
                if not answer.done():
                    answer.set_result(vector)

    async def ask(self, texts: list[str], kind: Kind) -> list[list[float]]:
        if self.embed is None or self._waiting.qsize() + len(texts) > MAX_WAITING:
            raise HTTPException(503, "not ready")
        loop = asyncio.get_running_loop()
        answers = [loop.create_future() for _ in texts]
        for text, answer in zip(texts, answers, strict=True):
            self._waiting.put_nowait((kind != "query", next(self._order), text, kind, answer))
        try:
            return list(await asyncio.gather(*answers))
        finally:
            for answer in answers:
                answer.cancel()


def create_app(loader: Callable[[], Embed] = load) -> FastAPI:
    line = Line()

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        worker = asyncio.create_task(line.run(loader))
        yield
        worker.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await worker

    app = FastAPI(title="Voxa embedder", lifespan=lifespan, docs_url=None, redoc_url=None)

    @app.get("/healthz")
    @app.get("/health")
    async def health() -> dict[str, str]:
        if line.embed is None:
            raise HTTPException(503, "loading the model")
        return {"status": "ok", "model": NAME}

    @app.post("/embed", response_model=EmbedOut)
    async def embed(payload: EmbedIn) -> EmbedOut:
        return EmbedOut(model=NAME, vectors=await line.ask(payload.texts, payload.kind))

    return app


app = create_app()
