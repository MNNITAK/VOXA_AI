"""The agent builder's API (§12). B2 owns this file."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from core.config.enums import SimRunStatus
from core.config.schemas import AgentConfig

Industry = Literal["education", "clinic", "real_estate", "retail", "services", "other"]
Purpose = Literal["receptionist", "lead_qualification", "appointments", "support", "collections", "reminders"]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class BuilderTemplate(BaseModel):
    id: str
    industry: Industry
    name: str
    description: str
    purposes: list[Purpose]
    #: Questions of the wizard that this kind of business needs.
    capture_fields: list[str]


class WizardAnswers(_In):
    """Everything the wizard asks. Enough to write an agent without the model."""

    template_id: str | None = Field(default=None, max_length=64)
    industry: Industry
    purpose: Purpose
    business_name: str = Field(min_length=1, max_length=160)
    about: str = Field(default="", max_length=4_000)
    #: What to find out from every caller.
    capture_fields: list[str] = Field(default_factory=list, max_length=15)
    escalate_when: list[str] = Field(default_factory=list, max_length=10)
    working_hours: str = Field(default="", max_length=500)
    languages: list[str] = Field(default=["hi-IN", "en-IN"], min_length=1, max_length=5)
    voice_id: str | None = Field(default=None, max_length=64)


class DraftOut(BaseModel):
    """Not saved: the owner reviews it and posts it to ``/agents``."""

    config: AgentConfig
    #: What was assumed and what is still to be filled in.
    notes: list[str]
    drafts_left_today: int


class QualityCheckCreate(_In):
    agent_id: str
    #: Ids from ``GET /builder/personas``; all when left out.
    personas: list[str] = Field(default_factory=list, max_length=10)
    calls: int = Field(default=5, ge=1, le=50)


class PersonaOut(BaseModel):
    id: str
    name: str
    description: str


class QualityCheckOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    agent_id: str
    agent_version: int
    status: SimRunStatus
    total: int
    passed: int
    failed: int
    cost_usd: float
    error: str | None
    created_at: datetime
    finished_at: datetime | None


class SimulatedCallOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    seq: int
    persona: str
    verdict: Literal["passed", "failed", "error"]
    #: ``[{"check", "detail"}]``
    failures: list[dict[str, Any]]
    transcript: list[dict[str, Any]]


class QualityCheckDetail(QualityCheckOut):
    results: list[SimulatedCallOut]
