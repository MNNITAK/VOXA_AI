"""Answers of ``/business`` (B5's file)."""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict

Language = Literal["en", "hi"]


class CallCounts(BaseModel):
    """Phone calls with customers: no browser tests, and no calls with the owner."""

    calls: int = 0
    inbound: int = 0
    outbound: int = 0
    #: Outbound calls that rang, and those that a person answered.
    rang: int = 0
    answered: int = 0


class HotLead(BaseModel):
    id: str
    name: str | None
    phone: str
    score: int | None
    last_interaction_at: datetime | None


class Missed(BaseModel):
    """Somebody to get back to. ``callback``: an agent promised it; ``no_answer``: they
    did not pick up last time; ``waiting``: interested, and nothing is planned."""

    reason: Literal["callback", "no_answer", "waiting"]
    #: Of the task for ``callback``, of the lead otherwise.
    id: str
    name: str | None = None
    phone: str | None = None
    #: What the caller wanted to know.
    question: str | None = None
    call_id: str | None = None
    since: datetime | None = None


class FollowUp(BaseModel):
    at: datetime
    name: str | None
    phone: str
    lead_id: str | None


class Booking(BaseModel):
    """An appointment with its time, or a lead that booked something else (``at`` is null)."""

    at: datetime | None
    name: str | None
    phone: str | None
    purpose: str | None = None
    lead_id: str | None = None
    call_id: str | None = None


class HotLeads(BaseModel):
    total: int
    items: list[HotLead]


class MissedList(BaseModel):
    total: int
    items: list[Missed]


class FollowUps(BaseModel):
    total: int
    items: list[FollowUp]


class Bookings(BaseModel):
    total: int
    items: list[Booking]


class HomeOut(BaseModel):
    #: False: no call and no lead yet, so there is nothing to show but what to do first.
    started: bool
    #: There are only self-demos, so these are shown.
    demo: bool
    timezone: str
    today: CallCounts
    hot_leads: HotLeads
    missed: MissedList
    followups: FollowUps
    bookings: Bookings


class DayPoint(BaseModel):
    date: date
    calls: int
    answered: int


class HourPoint(BaseModel):
    hour: int
    calls: int
    #: Calls that ended in a conversation, whoever called.
    answered: int


class LanguagePoint(BaseModel):
    language: str
    calls: int


class AnalyticsOut(BaseModel):
    demo: bool
    timezone: str
    first_day: date
    last_day: date
    totals: CallCounts
    #: Null where there is nothing to divide by, which is not the same as 0.
    answer_rate: float | None
    minutes: float
    cost_usd: float
    #: New leads of the period that an agent has talked to, and those of them that
    #: have booked or bought since.
    leads: int
    converted: int
    conversion: float | None
    cost_per_lead_usd: float | None
    days: list[DayPoint]
    hours: list[HourPoint]
    languages: list[LanguagePoint]


class DigestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    enabled: bool
    language: Language = "en"


class DigestOut(BaseModel):
    enabled: bool
    language: Language
    #: Local time of the owner, ``20:00``.
    at: str
    timezone: str
    #: Where it goes besides an open dashboard.
    telegram: bool
    email: bool
