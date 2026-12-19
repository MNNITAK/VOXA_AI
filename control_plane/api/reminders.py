"""Reminder and wake-up calls (ARCHITECTURE §11.1 P3, §12). P3's file."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query

from control_plane.api.deps import Scope
from control_plane.api.unbuilt import todo, unbuilt
from control_plane.personal.reminders import ReminderCreate, ReminderOut

router = APIRouter(prefix="/personal/reminders", tags=["personal"])


@router.get("", response_model=list[ReminderOut])
@unbuilt
async def list_reminders(scope: Scope, past: bool = Query(default=False)) -> Any:
    """What is coming, soonest first. With ``past``, what has been, latest first."""
    todo()


@router.post("", response_model=ReminderOut, status_code=201)
@unbuilt
async def add_reminder(payload: ReminderCreate, scope: Scope) -> Any:
    todo()


@router.delete("/{reminder_id}", response_model=None, status_code=204)
@unbuilt
async def cancel_reminder(reminder_id: str, scope: Scope) -> None:
    """Cancel it, and hang up if it is ringing. 404 for a brief of another kind."""
    todo()
