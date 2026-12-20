"""Reminder and wake-up calls (ARCHITECTURE §11.1 P3, §12). P3's file."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import Scope
from control_plane.db.session import get_session
from control_plane.personal import reminders
from control_plane.personal.reminders import ReminderCreate, ReminderOut

router = APIRouter(prefix="/personal/reminders", tags=["personal"])


def _user(scope: Scope) -> str:
    if not scope.user_id:
        raise HTTPException(403, "Sign in with your own account to use your assistant.")
    return scope.user_id


UserId = Annotated[str, Depends(_user)]
Db = Annotated[AsyncSession, Depends(get_session)]


@router.get("", response_model=list[ReminderOut])
async def list_reminders(user_id: UserId, session: Db, past: bool = Query(default=False)) -> Any:
    """What is coming, soonest first. With ``past``, what has been, latest first."""
    if past:
        return await reminders.past(session, user_id=user_id)
    return await reminders.upcoming(session, user_id=user_id)


@router.post("", response_model=ReminderOut, status_code=201)
async def add_reminder(payload: ReminderCreate, user_id: UserId, session: Db) -> Any:
    try:
        brief = await reminders.create(session, payload, user_id=user_id)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    return await reminders.show(session, brief)


@router.delete("/{reminder_id}", response_model=None, status_code=204)
async def cancel_reminder(reminder_id: str, user_id: UserId, session: Db) -> None:
    """Cancel it, and hang up if it is ringing. 404 for a brief of another kind."""
    try:
        await reminders.cancel(session, reminder_id, user_id=user_id)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
