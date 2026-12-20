"""The agent builder's API (§12). B2 owns this file."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from core.config.enums import SimRunStatus
from core.config.schemas import AgentConfig

Industry = Literal["education", "clinic", "real_estate", "retail", "services", "other"]
Purpose = Literal["receptionist", "lead_qualification", "appointments", "support", "collections", "reminders"]


ShortText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


#: The language the owner reads: notes and verdicts are written in it.
OwnerLanguage = Literal["en", "hi"]


class BuilderTemplate(BaseModel):
    id: str
    industry: Industry
    name: str
    description: str
    purposes: list[Purpose]
    #: What this kind of business asks its callers: ids of ``builder.templates.CAPTURE``.
    capture_fields: list[str]


class WizardAnswers(_In):
    """Everything the wizard asks. A description in plain words is enough, and so is
    a template with a name; what is missing is worked out from the rest."""

    template_id: str | None = Field(default=None, max_length=64)
    industry: Industry | None = None
    purpose: Purpose | None = None
    business_name: str = Field(default="", max_length=160)
    about: str = Field(default="", max_length=4_000)
    #: What to find out from every caller: ids of ``CAPTURE``, or the owner's own words.
    capture_fields: list[ShortText] = Field(default_factory=list, max_length=15)
    escalate_when: list[ShortText] = Field(default_factory=list, max_length=10)
    working_hours: str = Field(default="", max_length=500)
    #: The agent opens in the first one.
    languages: list[ShortText] = Field(default=["hi-IN", "en-IN"], min_length=1, max_length=5)
    voice_id: str | None = Field(default=None, max_length=64)
    owner_language: OwnerLanguage = "en"

    @model_validator(mode="after")
    def _something_to_go_on(self) -> WizardAnswers:
        if not self.about and not self.business_name:
            raise ValueError("describe the business, or give its name")
        return self


class DraftOut(BaseModel):
    """Not saved: the owner reviews it and posts it to ``/agents``."""

    config: AgentConfig
    #: What was assumed and what is still to be filled in.
    notes: list[str]
    drafts_left_today: int
    #: Why this is the standard script, not one written for the business. Null: it is.
    #: ``platform_limit`` and ``your_limit`` end at midnight in India.
    fallback: Literal["platform_limit", "your_limit", "unavailable"] | None = None


class QualityCheckCreate(_In):
    agent_id: str
    #: Ids from ``GET /builder/personas``; all when left out.
    personas: list[str] = Field(default_factory=list, max_length=10)
    #: ``SIM_MAX_CALLS`` at most.
    calls: int = Field(default=5, ge=1, le=50)
    owner_language: OwnerLanguage = "en"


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
    #: ``[{"check", "detail", "fix"}]``; ids of ``builder.checks.CHECKS``.
    failures: list[dict[str, Any]]
    #: Ids of the checks that went well.
    went_well: list[str]
    #: ``[{"role": "agent" | "user", "text"}]``
    transcript: list[dict[str, Any]]


class CheckSummary(BaseModel):
    """One check over all calls of a run."""

    check: str
    passed: int
    failed: int
    #: What happened and what to change, from the first calls that failed.
    details: list[str] = []
    fixes: list[str] = []


class QualityCheckDetail(QualityCheckOut):
    results: list[SimulatedCallOut]
    #: Checks that never failed, and those that did, worst first.
    went_well: list[CheckSummary]
    to_fix: list[CheckSummary]
