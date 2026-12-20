"""The knowledge API (§12). B1 owns this file."""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from core.config.enums import FactSheetStatus, KnowledgeStatus


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class FaqItem(_In):
    question: str = Field(min_length=1, max_length=500)
    answer: str = Field(min_length=1, max_length=2_000)


class UrlSource(_In):
    url: str = Field(max_length=2_000)
    title: str | None = Field(default=None, max_length=255)
    #: None: every agent of the workspace.
    agent_id: str | None = None


class FaqSource(_In):
    title: str = Field(default="FAQ", min_length=1, max_length=255)
    items: list[FaqItem] = Field(min_length=1, max_length=200)
    agent_id: str | None = None


class SampleSource(_In):
    agent_id: str | None = None


class SourceOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    agent_id: str | None
    kind: Literal["file", "url", "faq"]
    title: str
    url: str | None
    size_bytes: int
    status: KnowledgeStatus
    error: str | None
    chunk_count: int
    ingested_at: datetime | None
    created_at: datetime


class SearchIn(_In):
    query: str = Field(min_length=1, max_length=500)
    agent_id: str | None = None
    limit: int = Field(default=4, ge=1, le=10)


class PassageOut(BaseModel):
    source_id: str
    source_title: str
    heading: str | None
    text: str
    score: float


class SearchOut(BaseModel):
    #: False: the agent would promise a call back instead of answering.
    grounded: bool
    passages: list[PassageOut]


class FactSheetUpdate(_In):
    draft: str = Field(max_length=8_000)
    #: True: calls use this text from now on.
    approve: bool = False


class FactSheetOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    agent_id: str
    draft: str
    approved: str | None
    status: FactSheetStatus
    version: int
    approved_at: datetime | None
