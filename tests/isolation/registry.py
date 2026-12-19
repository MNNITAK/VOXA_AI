"""The growing isolation registry (ARCHITECTURE §2.2, finding 10).

``RESOURCE_FACTORIES`` maps a resource name to how the matrix creates one as
a given user and which routes take its id. ``test_matrix.py`` then checks, for
every registered route, that user B holding user A's id gets the same 404 as for
an id that does not exist and changes nothing, and that nothing A creates alters
what B's listings answer.

**Every PR that adds a tenant resource registers it here.** ``test_matrix.py``
fails while a mounted route is missing. Put :data:`CANARY` in the text a factory
stores, so a leak is recognisable wherever it surfaces.
"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from itertools import count
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from httpx import AsyncClient

#: ``async factory(client_as_user) -> id`` of a freshly created resource.
Factory = Callable[["AsyncClient"], Awaitable[str]]


#: Written into everything user A owns.
CANARY = "canary-of-a"

_numbers = count(9_100_000_000)
_delivery_ids = count(7_310_000_000_000_001)


def phone() -> str:
    """A fresh, valid Indian mobile number. Nothing dials it: telephony is fake."""
    return f"+91{next(_numbers)}"


@dataclass(frozen=True)
class Resource:
    factory: Factory
    #: Routes taking this resource's id, e.g. ``("GET", "/api/v1/agents/{id}")``.
    #: The placeholder is always ``{id}``. May carry a query string.
    routes: tuple[tuple[str, str], ...]
    #: List/export/stream endpoints that must never show another workspace's rows.
    listings: tuple[str, ...] = field(default=())
    #: Path-parameter names (as in the router) this resource satisfies, e.g. ``agent_id``.
    path_params: tuple[str, ...] = field(default=())
    #: JSON bodies for the ``routes`` that need a valid one to get past validation.
    bodies: dict[tuple[str, str], dict[str, Any]] = field(default_factory=dict)
    #: Other placeholders in ``routes`` that name something public, and what to put there.
    public_names: dict[str, str] = field(default_factory=dict)

    def url(self, path: str, id: str) -> str:
        return path.format(id=id, **self.public_names)


RESOURCE_FACTORIES: dict[str, Resource] = {}


def register(name: str, resource: Resource) -> None:
    if name in RESOURCE_FACTORIES:
        raise ValueError(f"isolation resource {name!r} registered twice")
    RESOURCE_FACTORIES[name] = resource


# --------------------------------------------------------------------------- #
#  Features in progress (§15.3): tests/isolation/resources
# --------------------------------------------------------------------------- #

#: Everything the features will register, built or not.
PLANNED: dict[str, Resource] = {}
#: Their routes without an id in the path, and what keeps tenants apart.
PLANNED_WITHOUT_ID: dict[tuple[str, str], str] = {}


def _is_built(method: str, path: str) -> bool:
    from control_plane.api.planned import unbuilt_routes

    return (method, _shape(path)) not in {(m, _shape(p)) for m, p in unbuilt_routes()}


def _shape(path: str) -> str:
    return re.sub(r"{[^}]+}", "{id}", path.split("?")[0])


def plan(name: str, resource: Resource) -> None:
    """Register what is built of ``resource``; the rest follows by itself."""
    PLANNED[name] = resource
    routes = tuple(r for r in resource.routes if _is_built(*r))
    listings = tuple(u for u in resource.listings if _is_built("GET", u))
    if routes or listings:
        register(name, replace(resource, routes=routes, listings=listings))


def plan_without_id(*routes: tuple[str, str], why: str) -> None:
    PLANNED_WITHOUT_ID.update(dict.fromkeys(routes, why))


def built_without_id() -> set[tuple[str, str]]:
    return {route for route in PLANNED_WITHOUT_ID if _is_built(*route)}


# --------------------------------------------------------------------------- #
#  Resources
# --------------------------------------------------------------------------- #

API = "/api/v1"


async def _insert(client: AsyncClient, row: object) -> str:
    """Store a row in the client's workspace, for resources no route creates."""
    from tests.db import system_session

    row.workspace_id = (await client.get(f"{API}/me")).json()["workspace"]["id"]
    async with system_session() as session:
        session.add(row)
        await session.flush()
        return row.id


async def create_agent(client: AsyncClient) -> str:
    from core.config.schemas import AgentConfig

    config = AgentConfig(name=CANARY, goal=CANARY).model_dump(mode="json")
    made = await client.post(f"{API}/agents", json={"name": CANARY, "config": config})
    assert made.status_code == 201, made.text
    return made.json()["id"]


async def create_contact(client: AsyncClient) -> str:
    from control_plane.db.models import Contact

    return await _insert(
        client, Contact(phone_number=phone(), name=CANARY, next_action=CANARY, notes=CANARY)
    )


async def create_number(client: AsyncClient) -> str:
    from control_plane.db.models import PhoneNumber

    return await _insert(client, PhoneNumber(e164=phone(), label=CANARY))


async def create_call(client: AsyncClient) -> str:
    """A failed call in every way a listing or an aggregate can notice."""
    from control_plane.api.monitor import hub
    from control_plane.db.models import Call

    now = datetime.now(UTC)
    call = Call(
        agent_id=await create_agent(client), contact_id=await create_contact(client),
        phone_number=phone(), direction="outbound", status="failed", outcome="interested",
        sentiment="positive", language="hi-IN", summary=CANARY, error=CANARY, room_name="r",
        turns=3, duration_s=60.0, cost_total=1.0, started_at=now, ended_at=now,
        transcript=[{"role": "user", "text": CANARY}],
        metrics={"turn_detail": [{"response_ms": 900.0, "llm_ttft_ms": 300.0}]},
    )
    call_id = await _insert(client, call)
    await hub.publish_snapshot(call_id, {"agent": CANARY}, workspace_id=call.workspace_id)
    return call_id


async def create_campaign(client: AsyncClient) -> str:
    made = await client.post(
        f"{API}/campaigns",
        json={
            "name": CANARY, "agent_id": await create_agent(client),
            "contacts": [{"phone_number": phone(), "name": CANARY}],
        },
    )
    assert made.status_code == 201, made.text
    return made.json()["id"]


async def create_vad_trace(client: AsyncClient) -> str:
    """The id is the call's: a trace has none of its own."""
    from control_plane.db.models import VadSession
    from control_plane.services.vad import ingest_chunks
    from tests.db import system_session
    from tests.test_vad_api import _trace

    call_id = await create_call(client)
    recorder, _ = _trace(frames=200)
    async with system_session() as session:
        row = await ingest_chunks(
            session, call_id, header=recorder.header(),
            chunks=[chunk.to_wire() for chunk in recorder.drain_chunks()],
            workspace_id=(await client.get(f"{API}/me")).json()["workspace"]["id"],
        )
        assert isinstance(row, VadSession) and row.frame_count
    return call_id


register(
    "agent",
    Resource(
        factory=create_agent,
        routes=(
            ("GET", f"{API}/agents/{{id}}"),
            ("PATCH", f"{API}/agents/{{id}}"),
            ("DELETE", f"{API}/agents/{{id}}"),
            ("POST", f"{API}/agents/{{id}}/duplicate"),
        ),
        listings=(f"{API}/agents",),
        path_params=("agent_id",),
        bodies={("PATCH", f"{API}/agents/{{id}}"): {"name": "taken over"}},
    ),
)
register(
    "number",
    Resource(
        factory=create_number,
        routes=(("PATCH", f"{API}/numbers/{{id}}"), ("GET", f"{API}/numbers/{{id}}/selftest")),
        listings=(f"{API}/numbers",),
        path_params=("number_id",),
        bodies={("PATCH", f"{API}/numbers/{{id}}"): {"label": "taken over"}},
    ),
)
register(
    "contact",
    Resource(
        factory=create_contact,
        routes=(
            ("GET", f"{API}/contacts/{{id}}"),
            ("PATCH", f"{API}/contacts/{{id}}"),
            ("DELETE", f"{API}/contacts/{{id}}"),
        ),
        listings=(
            f"{API}/contacts",
            f"{API}/contacts?search={CANARY}",
            f"{API}/contacts?needs_follow_up=true",
            f"{API}/contacts/pipeline",
        ),
        path_params=("contact_id",),
        bodies={("PATCH", f"{API}/contacts/{{id}}"): {"notes": "taken over"}},
    ),
)
register(
    "call",
    Resource(
        factory=create_call,
        routes=(
            ("GET", f"{API}/calls/{{id}}"),
            ("POST", f"{API}/calls/{{id}}/retry"),
            ("POST", f"{API}/calls/{{id}}/hangup"),
            ("POST", f"{API}/calls/web/{{id}}/connect"),
            ("GET", f"{API}/monitor/active/{{id}}"),
        ),
        listings=(
            f"{API}/calls",
            f"{API}/calls?status=failed",
            f"{API}/calls?search=%2B91",
            f"{API}/monitor/active",
            f"{API}/analytics/overview",
            f"{API}/analytics/timeseries",
            f"{API}/analytics/breakdown",
            f"{API}/analytics/latency",
            f"{API}/analytics/failures",
        ),
        path_params=("call_id",),
    ),
)
register(
    "campaign",
    Resource(
        factory=create_campaign,
        routes=(
            ("GET", f"{API}/campaigns/{{id}}"),
            ("GET", f"{API}/campaigns/{{id}}/contacts"),
            ("POST", f"{API}/campaigns/{{id}}/start"),
            ("POST", f"{API}/campaigns/{{id}}/pause"),
            ("POST", f"{API}/campaigns/{{id}}/resume"),
            ("DELETE", f"{API}/campaigns/{{id}}"),
        ),
        listings=(f"{API}/campaigns",),
        path_params=("campaign_id",),
    ),
)
register(
    "vad_trace",
    Resource(
        factory=create_vad_trace,
        routes=(
            ("GET", f"{API}/calls/{{id}}/vad"),
            ("GET", f"{API}/calls/{{id}}/vad/series"),
            ("GET", f"{API}/calls/{{id}}/vad/frames?from_ms=0&to_ms=500"),
            ("GET", f"{API}/calls/{{id}}/vad/segments"),
            ("DELETE", f"{API}/calls/{{id}}/vad"),
        ),
        path_params=("call_id",),
    ),
)


# --------------------------------------------------------------------------- #
#  Briefs, events and webhooks (F5)
# --------------------------------------------------------------------------- #


async def brief_body(client: AsyncClient, **over: Any) -> dict[str, Any]:
    return {
        "kind": "scheduled_intent",
        "target": {"phone": phone(), "name": CANARY},
        "agent_id": await create_agent(client),
        "objective": CANARY,
        "schedule": {"timezone": "Asia/Kolkata"},
        **over,
    }


async def create_brief(client: AsyncClient) -> str:
    """A draft with one attempt. It leaves a ``brief.created`` event."""
    from control_plane.db.models import BriefAttempt

    made = await client.post(f"{API}/briefs", json=await brief_body(client))
    assert made.status_code == 201, made.text
    await _insert(client, BriefAttempt(brief_id=made.json()["id"], attempt_no=1, error=CANARY))
    return made.json()["id"]


async def create_webhook(client: AsyncClient) -> str:
    made = await client.post(
        f"{API}/webhooks",
        json={"url": "https://hooks.example.com/x", "description": CANARY, "event_types": ["*"]},
    )
    assert made.status_code == 201, made.text
    return made.json()["id"]


async def create_delivery(client: AsyncClient) -> str:
    from control_plane.db.models import Event, WebhookDelivery

    webhook = await create_webhook(client)
    event = await _insert(client, Event(type="task.created", payload={"title": CANARY}))
    # A long id, so that finding it in an answer means something.
    row = WebhookDelivery(
        id=next(_delivery_ids), subscription_id=webhook, event_id=event, status="dead", attempts=6
    )
    return str(await _insert(client, row))


register(
    "brief",
    Resource(
        factory=create_brief,
        routes=(
            ("GET", f"{API}/briefs/{{id}}"),
            ("PATCH", f"{API}/briefs/{{id}}"),
            ("GET", f"{API}/briefs/{{id}}/attempts"),
            *(
                ("POST", f"{API}/briefs/{{id}}/{action}")
                for action in ("schedule", "pause", "resume", "cancel", "run-now", "rerun")
            ),
        ),
        listings=(f"{API}/briefs", f"{API}/briefs?status=draft", f"{API}/events"),
        path_params=("brief_id",),
        bodies={("PATCH", f"{API}/briefs/{{id}}"): {"version": 1, "objective": "taken over"}},
    ),
)
register(
    "webhook",
    Resource(
        factory=create_webhook,
        routes=(
            ("GET", f"{API}/webhooks/{{id}}"),
            ("PATCH", f"{API}/webhooks/{{id}}"),
            ("DELETE", f"{API}/webhooks/{{id}}"),
            ("POST", f"{API}/webhooks/{{id}}/test"),
            ("GET", f"{API}/webhooks/{{id}}/deliveries"),
        ),
        listings=(f"{API}/webhooks",),
        path_params=("webhook_id",),
        bodies={("PATCH", f"{API}/webhooks/{{id}}"): {"description": "taken over"}},
    ),
)
register(
    "webhook_delivery",
    Resource(
        factory=create_delivery,
        routes=(("POST", f"{API}/webhooks/deliveries/{{id}}/redeliver"),),
        listings=(f"{API}/events?type=task.*",),
        path_params=("delivery_id",),
    ),
)


# --------------------------------------------------------------------------- #
#  Connectors (F4)
# --------------------------------------------------------------------------- #


async def create_connector_account(client: AsyncClient) -> str:
    """Weather needs neither credentials nor network, so any install can connect it."""
    made = await client.post(f"{API}/connectors/weather/connect", json={})
    assert made.status_code == 201, made.text
    policies = [{"connector_id": "weather", "tool_name": "*", "mode": "never"}]
    changed = await client.put(f"{API}/tool-policies", json={"policies": policies})
    assert changed.status_code == 200, changed.text
    return made.json()["account"]["id"]


register(
    "connector_account",
    Resource(
        factory=create_connector_account,
        routes=(("DELETE", f"{API}/connectors/{{connector_id}}/accounts/{{id}}"),),
        listings=(f"{API}/connectors", f"{API}/tool-audit", f"{API}/tool-policies"),
        # connector_id names a catalogue entry, not a tenant's row.
        path_params=("account_id", "connector_id"),
        public_names={"connector_id": "weather"},
    ),
)


# --------------------------------------------------------------------------- #
#  Compliance (F3)
# --------------------------------------------------------------------------- #


async def create_dnc_entry(client: AsyncClient) -> str:
    """With the decision, the consent and the spending a call to this number leaves behind."""
    from control_plane.db.models import ComplianceAudit, ConsentRecord, UsageLedger
    from control_plane.metering.ledger import ledger_day

    number, now = phone(), datetime.now(UTC)
    audit = ComplianceAudit(
        phone=number, kind="dial", verdict="block", reason_codes=["ON_DNC"], actor=CANARY, gate_version="test"
    )
    consent = ConsentRecord(phone=number, kind="marketing", status="withdrawn", evidence={"reply": CANARY})
    usage = UsageLedger(
        day=ledger_day(now), pool="self", category="usd", amount=0.01, source_kind="call",
        source_id=f"{CANARY}{number}",
    )
    for row in (audit, consent, usage):
        row.workspace_id = (await client.get(f"{API}/me")).json()["workspace"]["id"]
        async with _system_session() as session:
            session.add(row)
    made = await client.post(f"{API}/compliance/dnc", json={"phone": number, "reason": CANARY})
    assert made.status_code == 201, made.text
    return made.json()["id"]


def _system_session():
    from tests.db import system_session

    return system_session()


register(
    "dnc_entry",
    Resource(
        factory=create_dnc_entry,
        routes=(
            ("DELETE", f"{API}/compliance/dnc/{{id}}"),
            ("POST", f"{API}/compliance/dnc/{{id}}/consent"),
        ),
        bodies={("POST", f"{API}/compliance/dnc/{{id}}/consent"): {"method": "written", "evidence": "They wrote to us."}},
        listings=(
            f"{API}/compliance/dnc",
            f"{API}/compliance/audit",
            f"{API}/compliance/consents",
            f"{API}/usage",
        ),
        path_params=("entry_id",),
    ),
)

# Last: they use the factories above.
from tests.isolation import resources  # noqa: E402, F401
