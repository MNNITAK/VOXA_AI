"""The contracts of the features in progress: agreed, hidden, and one line away from live (§15.3)."""

from __future__ import annotations

import inspect
import os

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest
from fastapi import APIRouter, FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from control_plane.api import planned
from control_plane.api.unbuilt import built, is_unbuilt, unbuilt
from control_plane.connectors import accounts, registry
from control_plane.connectors.adapters import voxa_business
from control_plane.connectors.base import RiskTier
from control_plane.db.models import ConnectorAccount, Event, User, Workspace
from control_plane.db.session import init_db, session_scope
from control_plane.events.types import RESERVED, EventType
from control_plane.jobs.features import Feature
from control_plane.jobs.runner import JobRunner
from control_plane.leads.schemas import LeadPolicyIO, ScoreWeights
from control_plane.notify.notices import NotifyPrefs, notice_for
from control_plane.scheduler import features, loop
from control_plane.tenancy import with_scope
from core.config.tool_names import ToolNameMap
from tests.db import system_session

PLANNED_CONNECTORS = {"gcal", "gmail", "gcontacts", "voxa_personal", "voxa_business"}


@pytest.fixture
async def client():
    from control_plane.main import app

    await init_db()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


# -- routes -------------------------------------------------------------------


async def test_unbuilt_routes_are_like_any_unknown_path(client):
    unknown = await client.get("/api/v1/no-such-thing")
    shown = (await client.get("/openapi.json")).json()["paths"]
    for method, path in sorted(planned.unbuilt_routes()):
        answer = await client.request(method, path, json={})
        assert (answer.status_code, answer.text) == (unknown.status_code, unknown.text), (method, path)
        assert method.lower() not in shown.get(path, {}), path


def test_the_plan_is_a_complete_schema():
    paths = planned.schema()["paths"]
    for method, path in planned.unbuilt_routes():
        assert paths[path][method.lower()]["x-unbuilt"], (method, path)


def test_no_unbuilt_body_does_anything():
    for router in planned.ROUTERS.values():
        for route in router.routes:
            if is_unbuilt(route):
                assert inspect.getsource(route.endpoint).rstrip().endswith("todo()"), route.path


async def test_taking_the_mark_off_mounts_the_route():
    router = APIRouter(prefix="/x")

    @router.get("/ready")
    async def ready() -> str:
        return "yes"

    @router.get("/later")
    @unbuilt
    async def later() -> str:
        return "no"

    app = FastAPI()
    app.include_router(built(router))
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        assert (await c.get("/x/ready")).json() == "yes"
        assert (await c.get("/x/later")).status_code == 404


# -- background work and events -----------------------------------------------


async def _nothing(_job) -> None: ...


def test_features_join_the_background_work():
    demo = Feature(
        "X1", jobs={"x.quick": _nothing}, slow_jobs={"x.slow": _nothing}, consumers=(lambda _e: (),),
        emits=frozenset({EventType.LEAD_SCORED}),
    )
    assert features.job_handlers([demo]) == {"x.quick": _nothing}
    assert features.slow_job_handlers([demo]) == {"x.slow": _nothing}
    assert len(features.consumers([demo])) == 1
    assert {"lead.scored", "lead.*"} <= set(features.subscribable([demo]))
    assert "lead.created" not in features.subscribable([demo])
    with pytest.raises(ValueError, match="x.quick"):
        features.job_handlers([demo, demo])


def test_every_kind_has_one_handler_and_one_runner():
    quick, slow, notify = (set(r().handlers) for r in (loop.job_runner, loop.slow_job_runner, loop.notify_runner))
    assert not (quick & slow or quick & notify or slow & notify)


async def test_a_runner_without_handlers_leaves_the_database_alone(monkeypatch):
    async def claim(*_a, **_k):
        raise AssertionError("asked for jobs of no kind")

    monkeypatch.setattr("control_plane.jobs.queue.claim", claim)
    assert await JobRunner({}, slots=1).drain() == 0


async def test_events_nothing_emits_are_not_offered(client):
    offered = set((await client.get("/api/v1/webhooks/event-types")).json())
    emitted = {t for f in features.FEATURES for t in f.emits}
    assert not offered & {t.value for t in RESERVED - emitted}
    assert {"*", "call.*", "task.created"} <= offered


def test_a_claim_on_a_phone_is_always_told():
    event = Event(type="phone.claim_requested", payload={"label": "home", "until": "2026-06-04T06:00:00+00:00"})
    assert "home" in notice_for(event, "Asia/Kolkata").body
    assert "4 Jun, 11:30 IST" in notice_for(event, "Asia/Kolkata").body
    assert NotifyPrefs(email=False, muted=[event.type]).allow("email", event.type)
    for kind in ("phone.claim_requested", "knowledge.failed", "callback.requested", "quality_check.completed"):
        assert notice_for(Event(type=kind, payload={})).body


# -- connectors ---------------------------------------------------------------


def test_planned_connectors_exist_for_nobody():
    assert PLANNED_CONNECTORS <= set(registry.CONNECTORS)
    assert not any(registry.available(c) for c in PLANNED_CONNECTORS)
    assert not PLANNED_CONNECTORS & {c.id for c in registry.catalog()}


async def test_planned_connectors_cannot_be_connected(client):
    unknown = await client.get("/api/v1/connectors/no-such/oauth/start")
    for name in PLANNED_CONNECTORS:
        answer = await client.get(f"/api/v1/connectors/{name}/oauth/start")
        assert (answer.status_code, answer.text) == (unknown.status_code, unknown.text)


@pytest.mark.parametrize("gmail_read", [False, True])
def test_planned_tools_can_be_offered_to_a_model(monkeypatch, gmail_read):
    from core.config.settings import get_settings

    monkeypatch.setattr(get_settings(), "gmail_read", gmail_read)
    tools = [t for cls in registry.CONNECTORS.values() for t in cls().tools()]
    names = [t.name for t in tools]
    assert len(names) == len(set(names))
    assert len({ToolNameMap(names).to_llm(n) for n in names}) == len(names)
    assert ("email.draft" in names) is gmail_read
    for tool in tools:
        # What ``connectors/schema.py`` checks; it would pass over anything else.
        for prop in tool.parameters["properties"].values():
            assert set(prop) <= {
                "type", "description", "enum", "minLength", "maxLength", "pattern", "minimum", "maximum",
                "items", "minItems", "maxItems",
            }, tool.name
        # The owner's calendar is nobody else's business unless the agent says so.
        if not tool.personal and tool.name.startswith("calendar."):
            assert tool.third_party_opt_in
    assert next(t for t in tools if t.name == "reminder.create").tier is RiskTier.WRITE


async def test_our_own_connectors_need_no_connecting(client, monkeypatch):
    """Once built: an account in every workspace, made once, and not in the catalogue."""
    monkeypatch.setattr(voxa_business.VoxaBusiness, "built", True)
    async with system_session() as session:
        user = User(external_id="internal-connector-owner")
        session.add(user)
        await session.flush()
        workspace = Workspace(name="x", owner_user_id=user.id)
        session.add(workspace)
        await session.flush()
        ws, owner = workspace.id, user.id
    with with_scope(ws):
        for _ in range(2):
            async with session_scope() as session:
                await accounts.ensure_internal(session, user_id=None)
        async with session_scope() as session:
            mine = await accounts.list_accounts(session)
            assert [(a.connector_id, a.user_id, a.status) for a in mine] == [("voxa_business", owner, "connected")]
            assert set(accounts.tools_of(mine)) == {"knowledge.search", "callback.request"}
            assert (await session.execute(select(func.count(ConnectorAccount.id)))).scalar_one() == 1
    assert "voxa_business" not in {c["id"] for c in (await client.get("/api/v1/connectors")).json()}
    tried = await client.delete(f"/api/v1/connectors/voxa_business/accounts/{mine[0].id}")
    assert tried.status_code == 404


# -- schemas and settings -----------------------------------------------------


def test_lead_rules_are_the_plans():
    weights = ScoreWeights().model_dump()
    assert weights == {
        "intent": 25, "timeline": 20, "budget": 15, "authority": 10, "urgency": 10,
        "engagement": 10, "sentiment": 5, "objection": 5, "objections_max": 15,
    }
    policy = LeadPolicyIO.model_validate({})  # an empty row
    assert not policy.followup.enabled
    assert policy.followup.total_max == 4
    with pytest.raises(ValueError):
        LeadPolicyIO.model_validate({"followup": {"total_max": 5}})


def test_new_settings_default_to_safe_limits():
    from core.config.settings import Settings

    settings = Settings(_env_file=None, scoring_llm="")
    assert settings.scoring_llm is settings.builder_llm is settings.knowledge_llm is None
    assert settings.knowledge_max_bytes == 5 * 1024 * 1024
    assert settings.sim_run_usd < settings.pool_sandbox_usd
