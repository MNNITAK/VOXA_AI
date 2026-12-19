"""Signals, policies and the leads API (§11.2 B3, §12). B3 owns this file."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from core.config.enums import FollowUpState, FollowUpStatus, LeadStage, LeadTemperature


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class LeadSignals(_Strict):
    """What the model reads out of a conversation. It never sees or sets the score.

    0 is nothing heard, 1 is clear and strong. None is unknown and earns nothing.
    """

    intent: float | None = Field(default=None, ge=0, le=1)
    timeline: float | None = Field(default=None, ge=0, le=1)
    budget: float | None = Field(default=None, ge=0, le=1)
    authority: float | None = Field(default=None, ge=0, le=1)
    urgency: float | None = Field(default=None, ge=0, le=1)
    engagement: float | None = Field(default=None, ge=0, le=1)
    sentiment: float | None = Field(default=None, ge=0, le=1)
    objections: list[str] = Field(default_factory=list, max_length=10)
    #: Said in so many words.
    not_interested: bool = False
    #: A visit, appointment or order was firmly agreed.
    booked: bool = False


class ScoreWeights(_Strict):
    """Points for a full signal. The defaults are §11.2's and add up to 95 before objections."""

    intent: int = Field(default=25, ge=0, le=100)
    timeline: int = Field(default=20, ge=0, le=100)
    budget: int = Field(default=15, ge=0, le=100)
    authority: int = Field(default=10, ge=0, le=100)
    urgency: int = Field(default=10, ge=0, le=100)
    engagement: int = Field(default=10, ge=0, le=100)
    sentiment: int = Field(default=5, ge=0, le=100)
    #: Taken off for each, up to ``objections_max`` together.
    objection: int = Field(default=5, ge=0, le=50)
    objections_max: int = Field(default=15, ge=0, le=100)


class ScoringPolicy(_Strict):
    weights: ScoreWeights = Field(default_factory=ScoreWeights)
    hot_from: int = Field(default=70, ge=1, le=100)
    warm_from: int = Field(default=40, ge=0, le=99)

    @model_validator(mode="after")
    def _in_order(self) -> ScoringPolicy:
        if self.warm_from >= self.hot_from:
            raise ValueError("warm_from must be below hot_from")
        return self


class FollowUpPolicy(_Strict):
    """B4's rules (finding 17). The upper bounds are limits, not suggestions."""

    #: Off: nobody is called again without being asked to.
    enabled: bool = False
    hot_recall_after_h: float = Field(default=4, ge=1, le=72)
    hot_recall_max: int = Field(default=2, ge=0, le=2)
    warm_gap_days: list[Annotated[int, Field(ge=1, le=60)]] = Field(default=[2, 4, 7], max_length=3)
    warm_max: int = Field(default=3, ge=0, le=3)
    #: Per lead, for good.
    total_max: int = Field(default=4, ge=0, le=4)


class LeadPolicyIO(_Strict):
    scoring: ScoringPolicy = Field(default_factory=ScoringPolicy)
    followup: FollowUpPolicy = Field(default_factory=FollowUpPolicy)


class LeadOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    contact_id: str
    name: str | None
    phone: str
    agent_id: str | None
    is_demo: bool
    stage: LeadStage
    source: str
    tags: list[str]
    score: int | None
    temperature: LeadTemperature | None
    why: str | None
    next_action: str | None
    #: Where the score came from, for showing the reason in the reader's language:
    #: ``points`` per signal, ``objections``, ``overrides``, ``no_answer_streak``, ``next``.
    breakdown: dict[str, Any] = Field(default_factory=dict)
    followup_state: FollowUpState
    next_followup_at: datetime | None
    interactions: int
    last_call_id: str | None
    last_interaction_at: datetime | None
    created_at: datetime


class FollowUpOut(BaseModel):
    """The latest decision of a follow-up rule."""

    model_config = ConfigDict(from_attributes=True)

    rule: Literal["hot_recall", "warm_sequence"]
    step: int
    status: FollowUpStatus
    due_at: datetime | None
    brief_id: str | None
    #: Why it was not made, or failed: a reason of the gate or of the brief.
    reason: str | None


class LeadDetail(LeadOut):
    notes: str
    signals: LeadSignals
    lost_reason: str | None
    no_answer_streak: int
    auto_recalls_total: int
    #: Whether the workspace calls leads again by itself.
    followup_enabled: bool
    followup: FollowUpOut | None
    #: On a do-not-call list: nobody calls them, and follow-up cannot be resumed.
    do_not_call: bool


class LeadList(BaseModel):
    items: list[LeadOut]
    total: int


class LeadUpdate(_Strict):
    stage: LeadStage | None = None
    tags: list[str] | None = Field(default=None, max_length=20)
    notes: str | None = Field(default=None, max_length=10_000)
    #: Only ``active`` and ``paused`` are the owner's to choose.
    followup_state: Literal[FollowUpState.ACTIVE, FollowUpState.PAUSED] | None = None


class MarkLost(_Strict):
    reason: str = Field(default="", max_length=255)


class ScoreOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    created_at: datetime
    call_id: str | None
    score: int
    previous_score: int | None
    temperature: LeadTemperature
    why: str
    next_action: str | None
    breakdown: dict[str, Any]


class TimelineItem(BaseModel):
    at: datetime
    kind: Literal["call", "score", "brief", "stage", "note"]
    #: Of the call or brief.
    ref_id: str | None
    title: str
    detail: str | None


class ImportOut(BaseModel):
    created: int
    updated: int
    #: ``[{"row", "error"}]``
    rejected: list[dict[str, Any]]
