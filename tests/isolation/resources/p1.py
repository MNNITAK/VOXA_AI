"""P1: phones, notes, tasks."""

from __future__ import annotations

from httpx import AsyncClient

from tests.isolation.registry import API, CANARY, Resource, _insert, phone, plan, plan_without_id

P = f"{API}/personal"


async def create_phone(client: AsyncClient) -> str:
    from control_plane.db.models import UserPhone

    return await _insert(client, UserPhone(user_id=client.user_id, e164=phone(), label=CANARY))


async def create_note(client: AsyncClient) -> str:
    from control_plane.db.models import Note

    return await _insert(client, Note(user_id=client.user_id, title=CANARY, body=CANARY))


async def create_task(client: AsyncClient) -> str:
    from control_plane.db.models import Task

    return await _insert(client, Task(user_id=client.user_id, title=CANARY))


plan(
    "phone",
    Resource(
        factory=create_phone,
        routes=(
            *(("POST", f"{P}/phones/{{id}}/{what}") for what in ("verify", "confirm", "release", "block-claim")),
            *((m, f"{P}/phones/{{id}}") for m in ("PATCH", "DELETE")),
        ),
        listings=(f"{P}/phones",),
        path_params=("phone_id",),
        bodies={
            ("POST", f"{P}/phones/{{id}}/confirm"): {"code": "000000"},
            ("PATCH", f"{P}/phones/{{id}}"): {"label": "taken over"},
        },
    ),
)
plan(
    "note",
    Resource(
        factory=create_note,
        routes=tuple((m, f"{P}/notes/{{id}}") for m in ("GET", "PATCH", "DELETE")),
        listings=(f"{P}/notes", f"{P}/notes?q=canary"),
        path_params=("note_id",),
        bodies={("PATCH", f"{P}/notes/{{id}}"): {"body": "taken over"}},
    ),
)
plan(
    "task",
    Resource(
        factory=create_task,
        routes=tuple((m, f"{P}/tasks/{{id}}") for m in ("PATCH", "DELETE")),
        listings=(f"{P}/tasks", f"{P}/tasks?q=canary"),
        path_params=("task_id",),
        bodies={("PATCH", f"{P}/tasks/{{id}}"): {"title": "taken over"}},
    ),
)
plan_without_id(
    ("GET", f"{P}/profile"), ("PUT", f"{P}/profile"), ("GET", f"{P}/inbound"), ("PUT", f"{P}/inbound"),
    ("POST", f"{P}/phones"), ("PUT", f"{P}/pin"),
    ("POST", f"{P}/pin/reset"), ("POST", f"{P}/telegram/link"), ("POST", f"{P}/notes"), ("POST", f"{P}/tasks"),
    ("GET", f"{P}/daily-calls"), ("PUT", f"{P}/daily-calls"),
    why="the caller's own, whatever is sent",
)
