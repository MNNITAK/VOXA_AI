"""Reminder and wake-up calls: briefs to the user's own phone (§11.1 P3, P5).

P3 owns this file. A reminder *is* a :class:`~control_plane.db.models.CallBrief`
of kind ``reminder`` or ``wakeup``; there is no second table and no second way to
dial. Retries until answered, snoozing and escalation are P5's.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.db.models import CallBrief


class ReminderCreate(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    kind: Literal["reminder", "wakeup"] = "reminder"
    #: What to say. A wake-up may have none.
    text: str = Field(default="", max_length=1_000)
    run_at: datetime
    #: RFC 5545, e.g. ``FREQ=DAILY``.
    recurrence: str | None = Field(default=None, max_length=500)
    #: One of the user's verified phones. Their primary one when left out.
    phone_id: str | None = None
    #: The task it is about.
    task_id: str | None = None


class ReminderOut(BaseModel):
    #: The brief's id.
    id: str
    kind: Literal["reminder", "wakeup"]
    text: str
    run_at: datetime | None
    recurrence: str | None
    status: str
    phone_label: str


async def create(
    session: AsyncSession, reminder: ReminderCreate, *, user_id: str, call_id: str | None = None
) -> CallBrief:
    """Schedule it. Raises ``ValueError`` with a sentence to say: no verified phone,
    a time in the past. The caller has heard the absolute time and said yes."""
    raise NotImplementedError
