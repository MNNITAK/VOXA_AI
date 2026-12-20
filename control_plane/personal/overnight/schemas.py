"""What the overnight API takes and answers (§12)."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from control_plane.personal.overnight.outcomes import Outcome

MAX_ITEMS = 10

Line = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
StepStatus = Literal["pending", "running", "done", "needs_input", "failed", "skipped"]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ListCreate(_In):
    #: One thing to do each, in the user's words.
    items: list[Line] = Field(min_length=1, max_length=MAX_ITEMS)


class ListStart(_In):
    #: Item id -> its ``action_hash``: the sentences the user read and said yes to.
    allow: dict[str, str] = Field(default_factory=dict, max_length=MAX_ITEMS)


class Allow(_In):
    action_hash: str = Field(max_length=64)


class StepOut(BaseModel):
    id: str
    title: str
    #: The user's own words that let it act by itself.
    permission: str | None
    status: StepStatus
    #: From the recorded results. Only ``sent`` means that something was sent or changed.
    outcome: Outcome
    #: A code for why it is not done: see ``service.Why``.
    why: str | None
    #: The answer, or a sentence about what went wrong. Can hold text written by
    #: others: show it as plain text.
    text: str | None
    #: Exactly what it would do or did.
    readback: str | None
    #: Set while there is something to say yes to.
    action_hash: str | None
    allowed: bool
    finished_at: datetime | None


class ListOut(BaseModel):
    id: str
    status: Literal["draft", "pending", "running", "done"]
    source: Literal["call", "dashboard"]
    created_at: datetime
    start_at: datetime | None
    report_at: datetime | None
    report_ready_at: datetime | None
    steps: list[StepOut]
