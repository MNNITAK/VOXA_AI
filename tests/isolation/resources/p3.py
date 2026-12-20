"""P3: reminders."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from httpx import AsyncClient

from tests.isolation.registry import API, CANARY, Resource, _insert, phone, plan, plan_without_id

P = f"{API}/personal/reminders"


async def create_reminder(client: AsyncClient) -> str:
    from control_plane.db.models import CallBrief

    at = datetime.now(UTC) + timedelta(days=1)
    return await _insert(
        client,
        CallBrief(
            user_id=client.user_id, kind="reminder", status="scheduled", target_phone=phone(),
            spec={"objective": CANARY}, run_at=at, next_attempt_at=at,
        ),
    )


plan(
    "reminder",
    Resource(
        factory=create_reminder,
        routes=(("DELETE", f"{P}/{{id}}"),),
        listings=(P,),
        path_params=("reminder_id",),
    ),
)
# ``phone_id`` and ``task_id`` in the body: add a test with another user's ids.
plan_without_id(("POST", P), why="tested in test_references.py")
