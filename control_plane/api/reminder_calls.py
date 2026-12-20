"""Worker routes for a reminder or wake-up call in progress, under ``/internal/v1`` (§11.1 P5)."""

from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import WorkerCall
from control_plane.db.session import get_session
from control_plane.personal import daily, reminders
from core.engine.tools.builtins.snooze import MAX_MINUTES

router = APIRouter(tags=["internal"])

Db = Annotated[AsyncSession, Depends(get_session)]


class SnoozeRequest(BaseModel):
    #: The usual time for this kind of call when they did not say.
    minutes: int | None = Field(default=None, ge=1, le=MAX_MINUTES)
    #: What they said last, oldest first. ``minutes`` only count if they are in it.
    heard: list[Annotated[str, Field(max_length=1_000)]] | None = Field(default=None, max_length=8)


class BriefingRequest(BaseModel):
    #: What they said to "is that you?", as it was heard.
    reply: str = Field(max_length=2_000)


class ReminderAnswer(BaseModel):
    status: Literal["ok", "refused"]
    #: For the model.
    content: str


@router.post("/calls/{call_id}/snooze", response_model=ReminderAnswer)
async def snooze_call(call: WorkerCall, payload: SnoozeRequest, session: Db) -> ReminderAnswer:
    """Schedule the next call. A brief: the scheduler places it and the gate decides."""
    try:
        at = await reminders.snooze(session, call.id, payload.minutes, heard=payload.heard)
    except ValueError as exc:
        return ReminderAnswer(status="refused", content=f"Error: no further call was set. {exc} Tell them so.")
    return ReminderAnswer(status="ok", content=f"The next call is at {at}. Say this time, then end the call.")


@router.post("/calls/{call_id}/reminder-done", response_model=ReminderAnswer)
async def reminder_done(call: WorkerCall, session: Db) -> ReminderAnswer:
    """They did it. Finishes the task that the reminder is about."""
    try:
        await reminders.mark_done(session, call.id)
    except ValueError as exc:
        return ReminderAnswer(status="refused", content=str(exc))
    return ReminderAnswer(status="ok", content="It is marked as done. Say goodbye and end the call.")


@router.post("/calls/{call_id}/daily-briefing", response_model=ReminderAnswer)
async def daily_briefing(
    call: WorkerCall, payload: BriefingRequest, session: Db,
    x_call_token: Annotated[str | None, Header()] = None,
) -> ReminderAnswer:
    """What there is to tell, once they said that it is them. Their words are judged here, not by the model."""
    try:
        told, content = await daily.tell(session, call.id, x_call_token, payload.reply)
    except ValueError as exc:
        return ReminderAnswer(status="refused", content=str(exc))
    return ReminderAnswer(status="ok" if told else "refused", content=content)
