"""The user's profile, phones, PIN, notes and tasks (ARCHITECTURE §11.1 P1, §12). P1's file."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Query

from control_plane.api.deps import Scope
from control_plane.api.unbuilt import todo, unbuilt
from control_plane.personal.schemas import (
    NoteCreate,
    NoteList,
    NoteOut,
    NoteUpdate,
    PhoneConfirm,
    PhoneCreate,
    PhoneOut,
    PinSet,
    ProfileOut,
    ProfileUpdate,
    TaskCreate,
    TaskList,
    TaskOut,
    TaskStatus,
    TaskUpdate,
    TelegramLinkOut,
    VerifyOut,
)

router = APIRouter(prefix="/personal", tags=["personal"])


@router.get("/profile", response_model=ProfileOut)
@unbuilt
async def get_profile(scope: Scope) -> Any:
    todo()


@router.put("/profile", response_model=ProfileOut)
@unbuilt
async def update_profile(payload: ProfileUpdate, scope: Scope) -> Any:
    todo()


# -- phones -------------------------------------------------------------------


@router.get("/phones", response_model=list[PhoneOut])
@unbuilt
async def list_phones(scope: Scope) -> Any:
    todo()


@router.post("/phones", response_model=PhoneOut, status_code=201)
@unbuilt
async def add_phone(payload: PhoneCreate, scope: Scope) -> Any:
    """Add a number. It is not verified until its code is confirmed."""
    todo()


@router.post("/phones/{phone_id}/verify", response_model=VerifyOut, status_code=202)
@unbuilt
async def verify_phone(phone_id: str, scope: Scope) -> Any:
    """Call it and speak a code. 429 when the number or the account has had its calls."""
    todo()


@router.post("/phones/{phone_id}/confirm", response_model=PhoneOut)
@unbuilt
async def confirm_phone(phone_id: str, payload: PhoneConfirm, scope: Scope) -> Any:
    """The code that was heard. A number of another account starts a claim instead."""
    todo()


@router.post("/phones/{phone_id}/release", response_model=None, status_code=204)
@unbuilt
async def release_phone(phone_id: str, scope: Scope) -> None:
    """Give a contested number to the account that claims it, now."""
    todo()


@router.post("/phones/{phone_id}/block-claim", response_model=PhoneOut)
@unbuilt
async def block_claim(phone_id: str, scope: Scope) -> Any:
    """Keep a contested number and end the claim."""
    todo()


@router.delete("/phones/{phone_id}", response_model=None, status_code=204)
@unbuilt
async def delete_phone(phone_id: str, scope: Scope) -> None:
    todo()


# -- PIN and Telegram ---------------------------------------------------------


@router.put("/pin", response_model=None, status_code=204)
@unbuilt
async def set_pin(payload: PinSet, scope: Scope) -> None:
    todo()


@router.post("/pin/reset", response_model=None, status_code=204)
@unbuilt
async def reset_pin(scope: Scope) -> None:
    """Remove the PIN and its lockouts. Needs a recent sign-in."""
    todo()


@router.post("/telegram/link", response_model=TelegramLinkOut, status_code=201)
@unbuilt
async def link_telegram(scope: Scope) -> Any:
    """The link that opens the bot. The same as connecting ``telegram``."""
    todo()


# -- notes --------------------------------------------------------------------


@router.get("/notes", response_model=NoteList)
@unbuilt
async def list_notes(
    scope: Scope,
    q: str | None = Query(default=None, max_length=200, description="By words and by meaning."),
    tag: str | None = Query(default=None, max_length=64),
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> Any:
    todo()


@router.post("/notes", response_model=NoteOut, status_code=201)
@unbuilt
async def add_note(payload: NoteCreate, scope: Scope) -> Any:
    todo()


@router.get("/notes/{note_id}", response_model=NoteOut)
@unbuilt
async def get_note(note_id: str, scope: Scope) -> Any:
    todo()


@router.patch("/notes/{note_id}", response_model=NoteOut)
@unbuilt
async def update_note(note_id: str, payload: NoteUpdate, scope: Scope) -> Any:
    todo()


@router.delete("/notes/{note_id}", response_model=None, status_code=204)
@unbuilt
async def delete_note(note_id: str, scope: Scope) -> None:
    todo()


# -- tasks --------------------------------------------------------------------


@router.get("/tasks", response_model=TaskList)
@unbuilt
async def list_tasks(
    scope: Scope,
    status: TaskStatus | None = None,
    limit: int = Query(default=50, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
) -> Any:
    todo()


@router.post("/tasks", response_model=TaskOut, status_code=201)
@unbuilt
async def add_task(payload: TaskCreate, scope: Scope) -> Any:
    todo()


@router.patch("/tasks/{task_id}", response_model=TaskOut)
@unbuilt
async def update_task(task_id: str, payload: TaskUpdate, scope: Scope) -> Any:
    todo()


@router.delete("/tasks/{task_id}", response_model=None, status_code=204)
@unbuilt
async def delete_task(task_id: str, scope: Scope) -> None:
    todo()
