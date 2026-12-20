"""Call Briefs: the API, what a finished call means for one, and what follows (§4, §12).

Nothing rings here except the simulator, and only when a test dials on purpose.
"""

from __future__ import annotations

import asyncio
import os
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import select, update  # noqa: E402

from control_plane.api import deps  # noqa: E402
from control_plane.briefs import completion, lifecycle, service  # noqa: E402
from control_plane.briefs.evaluate import analysis_config, evaluate, load_spec  # noqa: E402
from control_plane.briefs.on_complete import ON_COMPLETE_JOB, run_on_complete_job  # noqa: E402
from control_plane.briefs.presets import PRESETS  # noqa: E402
from control_plane.db.models import (  # noqa: E402
    Agent,
    BriefAttempt,
    Call,
    CallBrief,
    Contact,
    Event,
    Job,
    Task,
    UserPhone,
    WebhookDelivery,
)
from control_plane.db.session import session_scope  # noqa: E402
from control_plane.events.outbox import emit  # noqa: E402
from control_plane.events.types import EventType  # noqa: E402
from control_plane.jobs import ClaimedJob, queue  # noqa: E402
from control_plane.main import app  # noqa: E402
from control_plane.scheduler.dialer import finish_dials  # noqa: E402
from control_plane.sim import fake_telephony  # noqa: E402
from core.briefs.contract import BriefCreate  # noqa: E402
from core.config.schemas import AgentConfig  # noqa: E402
from tests.db import system_session  # noqa: E402
from tests.events import Tenant, make_tenant, quiet  # noqa: E402, F401
from tests.gate import allow  # noqa: E402

pytestmark = pytest.mark.usefixtures("quiet")
API = "/api/v1/briefs"
PHONE = "+919812345678"


def now() -> datetime:
    return datetime.now(timezone.utc)


@pytest.fixture
async def me() -> Tenant:
    return await make_tenant()


@pytest.fixture
async def agent(me) -> str:
    config = AgentConfig(name="Asha", goal="Help.").model_dump(mode="json")
    return (await me.add(Agent(name="Asha", config=config))).id


@pytest.fixture
async def client(me):
    app.dependency_overrides[deps.identify] = lambda: deps.TenantScope(
        workspace_id=me.workspace_id, source="identity", user_id=me.user_id
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac
    app.dependency_overrides.pop(deps.identify, None)


@pytest.fixture
def body(agent):
    def make(**over):
        schedule = {"timezone": "Asia/Kolkata", **over.pop("schedule", {})}
        base = {"kind": "scheduled_intent", "target": {"phone": PHONE, "name": "Ravi"}, "agent_id": agent}
        return {**base, "objective": "Ask about Tuesday.", "schedule": schedule, **over}

    return make


async def types(me, *skip) -> list[str]:
    return [e.type for e in await me.rows(Event) if e.type not in skip]


# -- create ------------------------------------------------------------------------


async def test_only_run_now_dials_and_once(client, me, body, monkeypatch):
    monkeypatch.setattr("control_plane.scheduler.dialer.can_dial", allow)
    with fake_telephony() as fake:
        draft = await client.post(API, json=body())
        assert draft.status_code == 201, draft.text
        assert (draft.json()["status"], draft.json()["next_attempt_at"]) == ("draft", None)
        path = f"{API}/{draft.json()['id']}"
        for action in ("schedule", "schedule"):
            answer = await client.post(f"{path}/{action}")
            assert (answer.status_code, answer.json()["status"]) == (200, "scheduled")
        assert answer.json()["next_attempt_at"]
        assert fake.sip_requests == [] and not fake.rooms
        assert await me.rows(Call) == [] and await me.rows(BriefAttempt) == [] and await me.rows(Job) == []
        for _ in range(3):
            answer = await client.post(f"{path}/run-now")
            assert answer.status_code == 200 and answer.json()["status"] in ("dialing", "in_progress")
        await finish_dials()
        assert len(fake.sip_requests) == 1
    assert await types(me, "call.started") == [
        "brief.created", "brief.scheduled", "brief.scheduled", "brief.dialing",
    ]


async def test_an_idempotency_key_makes_one_brief(client, me, body):
    wanted = body(idempotency_key="order-1")
    answers = await asyncio.gather(*(client.post(f"{API}?schedule=true", json=wanted) for _ in range(6)))
    assert sorted(a.status_code for a in answers) == [200] * 5 + [201]
    assert len({a.json()["id"] for a in answers}) == len(await me.rows(CallBrief)) == 1
    assert await types(me) == ["brief.created", "brief.scheduled"]

    # Still the same request after the brief has changed, and not a different one.
    path = f"{API}/{answers[0].json()['id']}"
    assert (await client.patch(path, json={"version": 1, "objective": "Other."})).status_code == 200
    assert (await client.post(f"{API}?schedule=true", json=wanted)).status_code == 200
    for other, query in ((wanted | {"objective": "Another."}, "?schedule=true"), (wanted, "")):
        assert (await client.post(API + query, json=other)).status_code == 409
    assert len(await me.rows(CallBrief)) == 1


@pytest.mark.parametrize("prefix", ["recall:", "snooze:", "occ:", "retry:", "next:", "rerun:"])
async def test_the_platforms_own_keys_cannot_be_taken(client, body, prefix):
    assert (await client.post(API, json=body(idempotency_key=f"{prefix}x:1"))).status_code == 400


@pytest.mark.parametrize(
    "over,code",
    [
        ({"schedule": {"timezone": "Mars/Base"}}, 400),
        ({"schedule": {"recurrence": "FREQ=MINUTELY"}}, 400),
        ({"schedule": {"recurrence": "FREQ=DAILY;BYMINUTE=1,2,3"}}, 400),
        ({"schedule": {"recurrence": "FREQ=DAILY;INTERVAL=0"}}, 400),
        ({"schedule": {"recurrence": "nonsense"}}, 400),
        ({"schedule": {"recurrence": "DTSTART:20260101T000000Z\nRRULE:FREQ=DAILY"}}, 400),
        ({"schedule": {"run_at": "2020-01-01T09:00:00+05:30"}}, 400),
        ({"schedule": {"expires_at": "2020-01-01T09:00:00+05:30"}}, 400),
        ({"schedule": {"run_at": "2030-01-01T09:00:00"}}, 422),
        ({"schedule": {"retries": {"max": 1, "backoff_s": [0]}}}, 400),
        ({"target": {"phone": "12345"}}, 422),
        ({"agent_id": None}, 400),
        ({"self_demo": True}, 400),
        ({"requested_purpose": "personal_self"}, 422),
        ({"schedule": {"run_at": "9999-12-31T23:59:59Z", "recurrence": "FREQ=DAILY"}}, 400),
        ({"schedule": {"expires_at": "9999-12-31T23:59:59Z"}}, 400),
        ({"target": {"phone": PHONE, "name": "a\x00b"}}, 400),
        ({"objective": "a\x00"}, 400),
        ({"idempotency_key": "a\x00"}, 400),
        ({"context": {"facts": {"a\x00": "b"}}}, 400),
        ({"target": {"phone": PHONE, "language": "x" * 500}}, 400),
        ({"preset": "x" * 500}, 400),
        ({"context": {"facts": {str(i): "x" * 1000 for i in range(100)}}}, 400),
        ({"on_complete": [{"type": "notify_owner"}] * 11}, 400),
        ({"on_complete": [{"type": "create_task", "title": "x", "due_in_s": 10**15}]}, 400),
        ({"on_complete": [{"type": "create_task", "title": "x", "due_in_s": -5}]}, 400),
        ({"on_complete": [{"type": "schedule_brief", "template": {}, "delay_s": 10**15}]}, 400),
        ({"on_complete": [{"type": "schedule_brief", "template": {"schedule": None}}]}, 400),
        ({"on_complete": [{"type": "schedule_brief", "template": {"target": None}}]}, 400),
        ({"on_complete": [{"type": "schedule_brief", "template": {"nonsense": 1}}]}, 400),
        ({"on_complete": [{"type": "schedule_brief", "template": {"agent_id": None}}]}, 400),
        ({"on_complete": [{"type": "schedule_brief", "template": {"agent_id": "nope"}}]}, 404),
        ({"on_complete": [{"type": "schedule_brief", "template": {"schedule": {"timezone": "Mars/Base"}}}]}, 400),
    ],
)
async def test_briefs_that_cannot_be_carried_out_are_refused(client, me, body, over, code):
    assert (await client.post(f"{API}?schedule=true", json=body(**over))).status_code == code
    assert await me.rows(CallBrief) == [] and await types(me) == []


async def test_a_series_never_gets_a_dial_time(client, body):
    rule = "FREQ=WEEKLY;BYDAY=MO;UNTIL=20300101T000000Z"
    made = (await client.post(f"{API}?schedule=true", json=body(schedule={"recurrence": rule}))).json()
    assert (made["status"], made["is_series"], made["next_attempt_at"]) == ("scheduled", True, None)
    assert (await client.post(f"{API}/{made['id']}/run-now")).status_code == 409


@pytest.mark.parametrize("state", ["verified", "unverified", "claimed", "a stranger's"])
async def test_only_your_own_verified_phone_makes_a_call_personal(client, me, body, state):
    whose = await make_tenant() if state == "a stranger's" else me
    number = f"+9198{uuid.uuid4().int % 10**8:08}"
    await whose.add(
        UserPhone(
            user_id=whose.user_id, e164=number, verified_at=None if state == "unverified" else now(),
            pending_claim_until=now() + timedelta(days=1) if state == "claimed" else None,
        )
    )
    made = await client.post(API, json=body(kind="reminder", target={"phone": number}))
    assert (made.json()["requested_purpose"] == "personal_self") is (state == "verified")


async def test_bulk_takes_the_good_rows_and_explains_the_bad(client, me, body):
    rows = [
        body(idempotency_key="r1"), body(idempotency_key="r1"), body(agent_id="nope"), body(target={"phone": "x"}),
        {"not": "a brief"}, body(schedule={"timezone": "Mars/Base"}), body(),
    ]
    answer = (await client.post(f"{API}/bulk", json={"briefs": rows, "schedule": True})).json()
    assert [i["status"] for i in answer["items"]] == [
        "created", "existing", "rejected", "rejected", "rejected", "rejected", "created",
    ]
    assert (answer["created"], answer["existing"], answer["rejected"]) == (2, 1, 4)
    assert len(await me.rows(CallBrief)) == 2 and all(i["error"] for i in answer["items"][2:6])
    too_many = {"briefs": [rows[0]] * 501}
    assert (await client.post(f"{API}/bulk", json=too_many)).status_code == 422


async def test_one_unstorable_row_fails_alone(client, me, body, monkeypatch):
    rows = [body(), body(objective="a\x00"), body(preset="x" * 500), body()]
    answer = (await client.post(f"{API}/bulk", json={"briefs": rows})).json()
    assert [i["status"] for i in answer["items"]] == ["created", "rejected", "rejected", "created"]

    # And one that only the database objects to.
    monkeypatch.setattr(service, "_check_content", lambda *_args: None)
    answer = (await client.post(f"{API}/bulk", json={"briefs": rows})).json()
    assert [i["status"] for i in answer["items"]] == ["created", "rejected", "rejected", "created"]
    assert len(await me.rows(CallBrief)) == 4


async def test_bulk_requests_with_the_same_keys_do_not_deadlock(client, me, body):
    rows = [body(idempotency_key=f"k{n}") for n in range(40)]
    answers = await asyncio.gather(
        *(client.post(f"{API}/bulk", json={"briefs": order}) for order in (rows, rows[::-1]))
    )
    assert sorted(a.json()["created"] for a in answers) == [0, 40]
    assert len(await me.rows(CallBrief)) == 40


async def test_follow_ups_may_not_be_nested_without_end(client, body):
    template: dict = {}
    for _ in range(10):
        template = {"on_complete": [{"type": "schedule_brief", "template": template}]}
    nested = body(on_complete=[{"type": "schedule_brief", "template": template}])
    assert (await client.post(API, json=nested)).status_code == 400
    fine = {"on_complete": [{"type": "schedule_brief", "template": {"objective": "Third call."}}]}
    assert (
        await client.post(API, json=body(on_complete=[{"type": "schedule_brief", "template": fine}]))
    ).status_code == 201


def _wide(count: int) -> dict:
    """A brief whose ``count`` actions are spread over two levels."""
    tasks = [{"type": "create_task", "title": "x"}]
    nested = {"type": "schedule_brief", "template": {"on_complete": tasks * 9}}
    return {"on_complete": [nested] * (count // 10) + tasks * (count % 10)}


async def test_nested_actions_count_towards_the_limit(client, body):
    assert (await client.post(API, json=body(**_wide(service.MAX_TOTAL_ACTIONS)))).status_code == 201
    refused = await client.post(API, json=body(**_wide(service.MAX_TOTAL_ACTIONS + 1)))
    assert refused.status_code == 400 and "actions" in refused.json()["detail"]


async def test_a_bulk_request_is_refused_before_any_work_if_it_asks_for_too_many_actions(client, me, body, monkeypatch):
    each = service.MAX_TOTAL_ACTIONS
    rows = [body(**_wide(each))] * (service.MAX_BULK_ACTIONS // each + 1)
    refused = await client.post(f"{API}/bulk", json={"briefs": rows})
    assert refused.status_code == 400 and "split" in refused.json()["detail"]
    assert await me.rows(CallBrief) == []
    # Whatever the shape of a row, counting it is safe.
    deep: dict = {}
    for _ in range(300):
        deep = {"on_complete": [{"type": "schedule_brief", "template": deep}]}
    odd = [deep, {"on_complete": 5}, {"on_complete": [5, {"template": 5}, {"template": {"on_complete": None}}]}]
    answer = (await client.post(f"{API}/bulk", json={"briefs": odd})).json()
    assert answer["rejected"] == 3


async def test_presets_make_valid_briefs(client, body):
    listed = (await client.get(f"{API}/presets")).json()
    assert [p["id"] for p in listed] == [p.id for p in PRESETS]
    for preset in listed:
        made = await client.post(API, json=body(kind=preset["kind"], preset=preset["id"], **preset["defaults"]))
        assert made.status_code == 201, made.text


# -- change ------------------------------------------------------------------------


async def test_an_edit_needs_the_version_it_was_made_from(client, body):
    path = f"{API}/{(await client.post(API, json=body())).json()['id']}"
    edits = await asyncio.gather(
        *(client.patch(path, json={"version": 1, "objective": f"Goal {n}"}) for n in range(4))
    )
    assert sorted(e.status_code for e in edits) == [200, 409, 409, 409]
    stored = (await client.get(path)).json()
    assert stored["version"] == 2 and stored["spec"]["objective"].startswith("Goal")
    assert (await client.patch(path, json={"version": 2, "objective": ""})).status_code == 422
    assert (await client.patch(path, json={"version": 2, "status": "done"})).status_code == 422


async def test_editing_the_goal_leaves_the_time_alone(client, body):
    made = (await client.post(f"{API}?schedule=true", json=body())).json()
    edited = (await client.patch(f"{API}/{made['id']}", json={"version": 1, "objective": "Z."})).json()
    assert made["run_at"] and (edited["run_at"], edited["next_attempt_at"]) == (made["run_at"], made["next_attempt_at"])


async def test_moving_a_scheduled_brief_moves_its_dial_time(client, body):
    made = (await client.post(f"{API}?schedule=true", json=body())).json()
    later = "2030-01-01T09:00:00+05:30"
    schedule = {"timezone": "Asia/Kolkata", "run_at": later}
    moved = await client.patch(f"{API}/{made['id']}", json={"version": 1, "schedule": schedule})
    assert datetime.fromisoformat(moved.json()["next_attempt_at"]) == datetime.fromisoformat(later)


async def test_pause_and_resume(client, body):
    made = (await client.post(f"{API}?schedule=true", json=body())).json()
    path = f"{API}/{made['id']}"
    first, again = [(await client.post(f"{path}/pause")).json() for _ in range(2)]
    assert first["paused_at"] == again["paused_at"] and first["status"] == "scheduled"
    resumed = (await client.post(f"{path}/resume")).json()
    assert (resumed["paused_at"], resumed["next_attempt_at"]) == (None, made["next_attempt_at"])
    await client.post(f"{path}/cancel")
    assert [(await client.post(f"{path}/{a}")).status_code for a in ("pause", "resume", "schedule", "run-now")] == [
        409
    ] * 4


async def ringing(me, brief_id: str, *, answered: bool = False) -> str:
    """The brief as the scheduler leaves it while its call is up."""
    async with system_session() as session:
        brief = await session.get(CallBrief, brief_id)
        brief.status, brief.attempts_made = ("in_progress" if answered else "dialing"), 1
        attempt = BriefAttempt(
            workspace_id=me.workspace_id, brief_id=brief_id, attempt_no=1, state="sip_requested"
        )
        session.add(attempt)
        await session.flush()
        call = Call(
            workspace_id=me.workspace_id, brief_id=brief_id, attempt_id=attempt.id, direction="outbound",
            agent_id=brief.agent_id, contact_id=brief.contact_id, phone_number=brief.target_phone,
            status="in_progress" if answered else "ringing", answered_at=now() if answered else None,
            started_at=now(),
        )
        session.add(call)
        await session.flush()
        attempt.call_id = call.id
        return call.id


async def test_cancel_stops_whatever_the_brief_is_doing_once(client, me, body):
    waiting = (await client.post(f"{API}?schedule=true", json=body())).json()["id"]
    live = (await client.post(f"{API}?schedule=true", json=body())).json()["id"]
    call_id = await ringing(me, live)
    with fake_telephony():
        for brief_id in (waiting, waiting, live, live):
            answer = await client.post(f"{API}/{brief_id}/cancel")
            assert (answer.status_code, answer.json()["status"]) == (200, "cancelled")
    (call,) = await me.rows(Call)
    assert (call.id, call.status, call.ended_reason) == (call_id, "canceled", "cancelled")
    assert (await types(me)).count("brief.cancelled") == 2
    assert (await client.get(f"{API}/{live}/attempts")).json()[0]["call_id"] == call_id


async def test_cancelling_a_series_cancels_what_it_has_planned(client, me, body):
    series = (await client.post(f"{API}?schedule=true", json=body(schedule={"recurrence": "FREQ=DAILY"}))).json()
    with me.scope():
        async with session_scope() as session:
            spec = BriefCreate.model_validate(
                body(parent_brief_id=series["id"], idempotency_key=f"occ:{series['id']}:2040-01-01")
            )
            planned, _ = await service.create(
                session, spec, user_id=me.user_id, schedule=True, system_key=True
            )
    other = (await client.post(f"{API}?schedule=true", json=body(parent_brief_id=series["id"]))).json()["id"]
    await client.post(f"{API}/{series['id']}/cancel")
    status = {b.id: b.status for b in await me.rows(CallBrief)}
    assert status == {series["id"]: "cancelled", planned.id: "cancelled", other: "scheduled"}


async def test_two_clicks_on_rerun_make_one_brief(client, me, body):
    actions = [{"type": "notify_owner"}]
    made = (await client.post(f"{API}?schedule=true", json=body(on_complete=actions))).json()["id"]
    assert (await client.post(f"{API}/{made}/rerun")).status_code == 409
    await client.post(f"{API}/{made}/cancel")
    answers = await asyncio.gather(*(client.post(f"{API}/{made}/rerun") for _ in range(3)))
    assert sorted(a.status_code for a in answers) == [200, 200, 201]
    (again,) = {a.json()["id"] for a in answers}
    brief = (await client.get(f"{API}/{again}")).json()
    assert (brief["parent_brief_id"], brief["status"]) == (made, "scheduled") and brief["spec"]["on_complete"]
    await client.post(f"{API}/{again}/cancel")
    assert (await client.post(f"{API}/{made}/rerun")).status_code == 201


async def test_the_list_filters_and_pages(client, body):
    for n in range(3):
        await client.post(f"{API}{'?schedule=true' if n else ''}", json=body())
    page = (await client.get(API, params={"status": "scheduled", "limit": 1})).json()
    assert (page["total"], len(page["items"])) == (2, 1)


async def test_events_can_be_read_back_in_order(client, body):
    for _ in range(3):
        await client.post(f"{API}?schedule=true", json=body())
    page = (await client.get("/api/v1/events", params={"type": "brief.*", "limit": 4})).json()
    ids = [e["id"] for e in page["items"]]
    assert ids == sorted(ids, reverse=True) and page["next_before"] == ids[-1]
    rest = (await client.get("/api/v1/events", params={"before": ids[-1]})).json()
    assert len(rest["items"]) == 2 and rest["next_before"] is None
    newer = (await client.get("/api/v1/events", params={"after": ids[1], "type": "brief.scheduled"})).json()
    # Anything another running transaction could have hidden is given again.
    assert newer["items"][0]["id"] == ids[0] and ids[1] not in [e["id"] for e in newer["items"]]


async def test_reading_on_from_an_event_never_misses_one_committed_late(client, me):
    """Ids are handed out when an event is written, not when it becomes visible."""
    written, commit = asyncio.Event(), asyncio.Event()

    async def slow() -> int:
        with me.scope():
            async with session_scope() as session:
                event = await emit(session, EventType.TASK_CREATED)
                written.set()
                await commit.wait()
                return event.id

    running = asyncio.create_task(slow())
    await written.wait()
    seen = await me.emit(EventType.TASK_CREATED)
    page = (await client.get("/api/v1/events")).json()
    assert [e["id"] for e in page["items"]] == [seen.id]
    commit.set()
    hidden = await running
    newer = (await client.get("/api/v1/events", params={"after": seen.id})).json()
    assert hidden < seen.id and [e["id"] for e in newer["items"]] == [hidden]


# -- how it went -------------------------------------------------------------------


def spec(**over) -> BriefCreate:
    base = {"kind": "scheduled_intent", "target": {"phone": PHONE}, "objective": "Agree a price."}
    return BriefCreate.model_validate({**base, "schedule": {"timezone": "Asia/Kolkata"}, **over})


def finished(outcome="goal_achieved", said="Yes.", status="done", **extracted):
    return SimpleNamespace(
        id="c", attempt_id=None, analysis_status=status, outcome=outcome, summary="S", extracted=extracted,
        transcript=[{"speaker": "user", "text": said}],
    )


PRICE = {"constraints": {"price": {"side": "buyer", "target": 900, "walk_away": 1000}}}
RATING = {"capture": {"fields": [{"name": "rating", "type": "integer", "required": True}]}}


@pytest.mark.parametrize(
    "over,call,success,reason",
    [
        ({}, finished(), True, ""),
        ({}, finished("not_interested"), False, "not interested"),
        ({}, finished("unknown"), None, ""),
        ({}, finished(status="failed"), None, "not analysed"),
        (PRICE, finished(final_price=1000), True, ""),
        (PRICE, finished(final_price=1001), False, "beyond the limit"),
        (RATING, finished(rating="4"), True, ""),
        (RATING, finished(rating=4.5), False, "not captured: rating"),
        (RATING, finished(rating="lovely"), False, "not captured: rating"),
        (RATING, finished(), False, "not captured: rating"),
        ({"kind": "wakeup"}, finished(said=" "), False, "nobody spoke"),
        ({"success_criteria": {"description": "d", "required_fields": ["day"]}}, finished(), False, "day"),
    ],
)
def test_fixed_rules_have_the_last_word(over, call, success, reason):
    result = evaluate(spec(**over), call, now=now())
    assert result.success is success and reason in result.reason
    assert ("PRICE_LIMIT" in result.violations) is (reason == "beyond the limit")


def test_the_analysis_looks_for_what_the_brief_wants():
    config = AgentConfig(name="A", goal="Sell.", capture_fields=[{"name": "rating"}, {"name": "city"}])
    asked = analysis_config(config, spec(**RATING, **PRICE))
    assert asked.goal.startswith("Agree a price.")
    assert [(f.name, str(f.type)) for f in asked.capture_fields] == [
        ("city", "string"), ("rating", "number"), ("final_price", "number"),
    ]
    assert config.goal == "Sell." and analysis_config(config, None) is config


ACTIONS = [
    {"type": "update_crm", "stage": "qualified", "tags": ["hot"]},
    {"type": "create_task", "title": "Send the papers", "due_in_s": 3600},
    {"type": "notify_owner", "channels": ["telegram"], "only_if": "success"},
    {"type": "notify_owner", "channels": ["telegram"], "only_if": "failure"},
    {"type": "schedule_brief", "template": {"objective": "Did they arrive?"}, "delay_s": 86400},
]


async def finish(me, call_id: str, **report) -> None:
    with me.scope():
        async with session_scope() as session:
            await lifecycle.finalise(session, call_id, **report)


async def run_actions(me, *, times: int = 1) -> int:
    jobs = [j for j in await me.rows(Job) if j.kind == ON_COMPLETE_JOB]
    for job in jobs * times:
        with me.scope():
            await run_on_complete_job(
                ClaimedJob(job.id, job.kind, job.payload, me.workspace_id, 1, 5, "test")
            )
    return len(jobs)


async def test_a_finished_call_gives_the_brief_its_result_and_runs_the_actions_once(client, me, body):
    contact = await me.add(Contact(phone_number=PHONE, name="Ravi", tags=["old"]))
    hook = await me.webhook("brief.failed")
    made = await client.post(
        f"{API}?schedule=true",
        json=body(
            target={"phone": PHONE, "name": "Ravi", "contact_id": contact.id}, **RATING,
            on_complete=[*ACTIONS, {"type": "send_webhook", "subscription_id": hook.id}],
        ),
    )
    brief_id = made.json()["id"]
    call_id = await ringing(me, brief_id, answered=True)
    analysed = {"outcome": "goal_achieved", "summary": "Agreed.", "extracted": {"rating": 4}, "sentiment": "positive"}
    for _ in range(2):  # the worker repeats its report
        await finish(
            me, call_id, status="completed", transcript=[{"speaker": "user", "text": "Yes"}], **analysed
        )

    brief = (await client.get(f"{API}/{brief_id}")).json()
    assert (brief["status"], brief["outcome"]) == ("done", "goal_achieved")
    assert brief["result"]["success"] is True and brief["result"]["captured"] == {"rating": 4}
    assert (await types(me)).count("brief.completed") == 1 and (await types(me)).count("call.ended") == 1

    assert await run_actions(me, times=2) == 6
    (contact,) = await me.rows(Contact)
    assert contact.stage == "qualified" and contact.tags == ["old", "hot"] and contact.fields["rating"] == 4
    (task,) = await me.rows(Task)
    assert (task.title, task.user_id, task.source) == ("Send the papers", me.user_id, "brief")
    (notice,) = [e for e in await me.rows(Event) if e.type == "notification.created"]
    assert notice.payload["title"] == "The call to Ravi succeeded" and "Agreed." in notice.payload["body"]
    (delivery,) = await me.rows(WebhookDelivery)  # asked for, so not filtered by its event types
    events = {e.id: e.type for e in await me.rows(Event)}
    assert events[delivery.event_id] == "brief.completed"
    (child,) = [b for b in await me.rows(CallBrief) if b.parent_brief_id == brief_id]
    assert (child.status, child.spec["objective"], child.spec["on_complete"]) == (
        "scheduled", "Did they arrive?", [],
    )
    assert child.next_attempt_at > now() + timedelta(hours=23)
    assert len(await me.rows(Call)) == 1


async def test_an_unanswered_brief_fails_and_only_tells(client, me, body):
    once = {"retries": {"max": 0}}
    made = await client.post(f"{API}?schedule=true", json=body(on_complete=ACTIONS, schedule=once))
    call_id = await ringing(me, made.json()["id"])
    await finish(me, call_id, status="no_answer")
    (brief,) = await me.rows(CallBrief)
    assert (brief.status, await types(me, "brief.created", "brief.scheduled")) == (
        "failed", ["call.not_answered", "brief.failed"],
    )
    assert await run_actions(me, times=2) == 2
    (notice,) = [e for e in await me.rows(Event) if e.type == "notification.created"]
    assert "did not succeed" in notice.payload["title"]
    assert await me.rows(Task) == [] and len(await me.rows(CallBrief)) == 1


async def test_a_price_past_the_limit_alarms_the_owner(client, me, body):
    made = await client.post(f"{API}?schedule=true", json=body(**PRICE))
    call_id = await ringing(me, made.json()["id"], answered=True)
    await finish(
        me, call_id, status="completed", transcript=[{"speaker": "user", "text": "1200 then"}],
        outcome="goal_achieved", summary="Agreed at 1200.", extracted={"final_price": 1200},
    )
    (brief,) = await me.rows(CallBrief)
    assert brief.result["success"] is False and brief.result["violations"] == ["PRICE_LIMIT"]
    assert "notification.created" in await types(me)


async def test_a_redacted_call_says_nothing(client, me, body):
    made = await client.post(f"{API}?schedule=true", json=body())
    call_id = await ringing(me, made.json()["id"], answered=True)
    async with system_session() as session:
        await session.execute(update(Call).where(Call.id == call_id).values(redacted=True))
    await finish(me, call_id, status="completed")
    assert not [t for t in await types(me) if t.startswith("call.")]


async def test_an_action_whose_target_is_gone_changes_nothing(client, me, body, agent):
    made = await client.post(f"{API}?schedule=true", json=body(on_complete=ACTIONS))
    call_id = await ringing(me, made.json()["id"], answered=True)
    await finish(
        me, call_id, status="completed", outcome="goal_achieved", summary="S", extracted={},
        transcript=[{"speaker": "user", "text": "Yes"}],
    )
    async with system_session() as session:
        await session.execute(update(Agent).where(Agent.id == agent).values(is_active=False))
    await run_actions(me, times=2)
    assert len(await me.rows(CallBrief)) == 1
    told = [e.payload["title"] for e in await me.rows(Event) if e.type == "notification.created"]
    assert told.count("A follow-up call was not scheduled") == 1


@pytest.mark.parametrize("lost", ["dead", "running", "queued"])
async def test_a_brief_is_finished_even_if_its_analysis_died(client, me, body, lost):
    from control_plane.scheduler.reconciler import reconcile_once

    made = await client.post(f"{API}?schedule=true", json=body(on_complete=[{"type": "notify_owner"}]))
    call_id = await ringing(me, made.json()["id"], answered=True)
    await finish(me, call_id, status="completed", transcript=[{"speaker": "user", "text": "Yes"}])
    async with system_session() as session:
        jobs = select(Job).where(Job.workspace_id == me.workspace_id, Job.kind == "call.analyze")
        job = (await session.execute(jobs)).scalar_one()
        if lost != "queued":
            job.status, job.lease_until = "running", now() - timedelta(seconds=1)
        if lost == "dead":
            job.attempts = job.max_attempts
    if lost == "dead":
        claimed = await queue.claim("x", kinds=["call.analyze"], limit=1_000, now=now())
        assert [j for j in claimed if j.workspace_id == me.workspace_id] == []

    for _ in range(2):
        await reconcile_once()
    brief = (await client.get(f"{API}/{made.json()['id']}")).json()
    (call,) = await me.rows(Call)
    if lost != "dead":  # somebody will still do it
        assert brief["result"] is None and call.analysis_status == "pending"
        return
    assert call.analysis_status == "failed" and brief["result"]["success"] is None
    assert (await types(me)).count("brief.completed") == 1
    assert len([j for j in await me.rows(Job) if j.kind == ON_COMPLETE_JOB]) == 1


async def test_old_rows_without_a_contract_are_left_alone(me):
    brief = await me.add(CallBrief(kind="instant", status="done", target_phone=PHONE, spec={}, created_by="user"))
    assert load_spec(brief) is None
    with me.scope():
        async with session_scope() as session:
            row = (await session.execute(select(CallBrief))).scalar_one()
            await completion.record_result(session, finished(), row, now=now())
    assert (await types(me)) == ["brief.completed"]
