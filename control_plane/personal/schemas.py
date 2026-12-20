"""What the personal API takes and answers (§12). P1 owns this file."""

from __future__ import annotations

from datetime import datetime, time
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class _Out(BaseModel):
    model_config = ConfigDict(from_attributes=True)


# -- profile ------------------------------------------------------------------


class ProfileUpdate(_In):
    """Only the fields given are changed."""

    display_name: str | None = Field(default=None, max_length=160)
    #: IANA name.
    timezone: str | None = Field(default=None, max_length=64)
    language: str | None = Field(default=None, max_length=16)
    voice_id: str | None = Field(default=None, max_length=64)
    greeting_style: str | None = Field(default=None, max_length=32)
    quiet_hours_start: time | None = None
    quiet_hours_end: time | None = None
    require_pin_inbound: bool | None = None


class ProfileOut(_Out):
    display_name: str | None
    timezone: str | None
    language: str | None
    voice_id: str | None
    greeting_style: str | None
    quiet_hours_start: time | None
    quiet_hours_end: time | None
    require_pin_inbound: bool
    has_pin: bool
    personal_agent_id: str | None
    telegram_linked: bool


class InboundIn(_In):
    """Who answers when the user calls the shared number from their own phone."""

    #: One of their business agents. Null: their assistant.
    agent_id: str | None = Field(max_length=36)


class InboundOut(BaseModel):
    agent_id: str | None
    #: The chosen agent cannot answer (deleted, switched off, or without a usable
    #: provider), so the assistant does.
    unavailable: bool
    #: The number to call. Null: the platform has none yet.
    number: str | None
    #: Only a verified phone is recognised.
    phone_verified: bool
    has_pin: bool


# -- phones (verification and takeover) ---------------------------------------


class PhoneCreate(_In):
    #: +91 and ten digits.
    phone: str = Field(max_length=20)
    label: str = Field(default="", max_length=64)


class PhoneOut(_Out):
    id: str
    e164: str
    label: str
    is_primary: bool
    #: ``claiming``: verified here, and another account's until ``claim_until``.
    #: ``contested``: verified here, and another account is claiming it.
    status: Literal["unverified", "verified", "claiming", "contested"]
    verified_at: datetime | None
    claim_until: datetime | None


class VerifyOut(BaseModel):
    """A call is on its way. The code is spoken, and never in an answer or a log."""

    call_id: str
    expires_at: datetime


class PhoneConfirm(_In):
    code: str = Field(pattern=r"^\d{6}$", repr=False)


class PhoneUpdate(_In):
    """Only the fields given are changed."""

    label: str | None = Field(default=None, max_length=64)
    #: The one that reminders ring. Only a verified phone, and only ``true``.
    is_primary: Literal[True] | None = None


class PinSet(_In):
    pin: str = Field(pattern=r"^\d{6,8}$", repr=False)
    #: Needed once there is a PIN.
    current_pin: str | None = Field(default=None, pattern=r"^\d{6,8}$", repr=False)


class TelegramLinkOut(BaseModel):
    """Shown once."""

    url: str
    expires_at: datetime


# -- notes and tasks ----------------------------------------------------------

Source = Literal["call", "dashboard", "telegram"]
#: ``brief``: the follow-up of a call (``on_complete``).
StoredSource = Literal["call", "dashboard", "telegram", "brief"]


class NoteCreate(_In):
    body: str = Field(min_length=1, max_length=10_000)
    title: str | None = Field(default=None, max_length=255)
    tags: list[str] = Field(default_factory=list, max_length=20)


class NoteUpdate(_In):
    body: str | None = Field(default=None, min_length=1, max_length=10_000)
    title: str | None = Field(default=None, max_length=255)
    tags: list[str] | None = Field(default=None, max_length=20)


class NoteOut(_Out):
    id: str
    title: str | None
    body: str
    tags: list[str]
    source: StoredSource
    call_id: str | None
    created_at: datetime
    updated_at: datetime


class NoteList(BaseModel):
    items: list[NoteOut]
    total: int


TaskStatus = Literal["open", "done", "cancelled"]


class TaskCreate(_In):
    title: str = Field(min_length=1, max_length=500)
    notes: str | None = Field(default=None, max_length=5_000)
    due_at: AwareDatetime | None = None
    priority: int = Field(default=0, ge=0, le=3)


class TaskUpdate(_In):
    title: str | None = Field(default=None, min_length=1, max_length=500)
    notes: str | None = Field(default=None, max_length=5_000)
    due_at: AwareDatetime | None = None
    priority: int | None = Field(default=None, ge=0, le=3)
    status: TaskStatus | None = None


class TaskOut(_Out):
    id: str
    title: str
    notes: str | None
    status: TaskStatus
    priority: int
    due_at: datetime | None
    remind_brief_id: str | None
    source: StoredSource
    call_id: str | None
    completed_at: datetime | None
    created_at: datetime


class TaskList(BaseModel):
    items: list[TaskOut]
    total: int
