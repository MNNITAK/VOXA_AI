"""Control-plane API tests.

Runs against the per-process Postgres database (tests/conftest.py) so it never touches the operator's
real data, and covers the paths the dashboard actually depends on.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# The throwaway Postgres database is created by tests/conftest.py.
os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import select  # noqa: E402

from control_plane.db.models import BriefAttempt  # noqa: E402
from control_plane.db.session import init_db  # noqa: E402
from control_plane.main import app  # noqa: E402
from core.config.schemas import AgentConfig  # noqa: E402
from tests.calls import run_dials  # noqa: E402
from tests.db import system_session  # noqa: E402

API = "/api/v1"


_db_ready = False


@pytest.fixture(autouse=True)
async def _database():
    # Function-scoped: pytest-asyncio gives each test its own event loop, and a
    # module-scoped async fixture would bind the engine to a loop that is
    # already closed by the second test.
    global _db_ready
    if not _db_ready:
        await init_db()
        _db_ready = True
    yield


#: The worker's side of the API (control_plane/api/internal.py).
RESOLVE = "/internal/v1/numbers/inbound/resolve"
SERVICE = {"X-Service-Token": os.environ["SERVICE_TOKEN"]}


@pytest.fixture
async def client():
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as ac:
        yield ac


# --------------------------------------------------------------------------- #
#  Metadata
# --------------------------------------------------------------------------- #


async def test_health(client):
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


async def test_meta_enums_cover_the_dashboard_dropdowns(client):
    data = (await client.get(f"{API}/meta/enums")).json()
    for key in ("roles", "personalities", "speaking_styles", "call_outcomes"):
        assert data[key], f"{key} should not be empty"


async def test_meta_languages_include_the_target_markets(client):
    codes = {lang["code"] for lang in (await client.get(f"{API}/meta/languages")).json()}
    # The brief is pitched at a China-based agency serving many countries.
    for expected in ("zh-CN", "zh-TW", "yue-HK", "ar-SA", "hi-IN", "es-ES", "en-US"):
        assert expected in codes


async def test_meta_defaults_round_trip_through_the_config_model(client):
    defaults = (await client.get(f"{API}/meta/defaults")).json()
    # The new-agent form is seeded from this; it must be valid input to the engine.
    assert AgentConfig.model_validate(defaults).name == "New Agent"


# --------------------------------------------------------------------------- #
#  Providers
# --------------------------------------------------------------------------- #


async def test_provider_catalogue_is_populated(client):
    providers = (await client.get(f"{API}/providers")).json()
    ids = {p["id"] for p in providers}
    assert {"deepgram", "elevenlabs", "openai", "anthropic", "cartesia"} <= ids

    stt = (await client.get(f"{API}/providers", params={"modality": "stt"})).json()
    assert all(p["modality"] == "stt" for p in stt)


async def test_provider_health_reports_breakers(client):
    data = (await client.get(f"{API}/admin/providers/health")).json()
    assert "breakers" in data and "unhealthy" in data


async def test_recommended_chain_is_language_aware(client):
    zh = (await client.get(f"{API}/providers/recommended", params={"language": "zh-CN"})).json()
    assert zh["stt"], "Mandarin should have a recommended STT ladder"
    # Azure is the strongest Mandarin option and should lead.
    assert zh["stt"][0]["provider"] == "azure"

    hi = (await client.get(f"{API}/providers/recommended", params={"language": "hi-IN"})).json()
    assert hi["tts"][0]["provider"] == "sarvam"


async def test_chain_test_reports_missing_credentials_rather_than_failing(client):
    """An unconfigured chain must give a clear diagnosis, not a 500."""
    response = await client.post(
        f"{API}/admin/providers/test-chain",
        json={
            "modality": "tts",
            "chain": {"links": [{"provider": "elevenlabs", "model": "eleven_flash_v2_5"}]},
            "sample": "hello",
        },
    )
    assert response.status_code == 200
    result = response.json()["results"][0]
    assert result["ok"] is False
    assert "credential" in (result["error"] or "").lower()


# --------------------------------------------------------------------------- #
#  Agents
# --------------------------------------------------------------------------- #


async def test_agent_crud_and_prompt_preview(client):
    defaults = (await client.get(f"{API}/meta/defaults")).json()
    defaults.update(
        name="API Test Agent",
        role="sales",
        goal="Qualify {{company}} as a lead.",
        system_prompt="You represent Test Corp.",
        variables={"company": "Acme"},
    )

    created = await client.post(
        f"{API}/agents",
        json={"name": "API Test Agent", "description": "created by tests", "config": defaults},
    )
    assert created.status_code == 201
    agent_id = created.json()["id"]

    fetched = await client.get(f"{API}/agents/{agent_id}")
    assert fetched.json()["name"] == "API Test Agent"

    # The stored config name is kept in sync with the display name.
    assert fetched.json()["config"]["name"] == "API Test Agent"

    updated = await client.patch(f"{API}/agents/{agent_id}", json={"description": "renamed"})
    assert updated.json()["description"] == "renamed"

    duplicated = await client.post(f"{API}/agents/{agent_id}/duplicate")
    assert duplicated.status_code == 201
    assert duplicated.json()["name"].endswith("(copy)")

    preview = await client.post(f"{API}/agents/preview-prompt", json=defaults)
    body = preview.json()
    assert "Test Corp" in body["prompt"]
    assert "Acme" in body["prompt"], "variables should be substituted"
    assert body["unresolved_variables"] == []

    assert (await client.delete(f"{API}/agents/{agent_id}")).status_code == 204


async def test_prompt_preview_flags_unresolved_variables(client):
    defaults = (await client.get(f"{API}/meta/defaults")).json()
    defaults["goal"] = "Call {{customer_name}} about {{order_id}}."
    defaults["variables"] = {"customer_name": "Jo"}

    body = (await client.post(f"{API}/agents/preview-prompt", json=defaults)).json()
    # A placeholder with no value would be spoken literally on a live call, so
    # the UI needs to warn about it before launch.
    assert body["unresolved_variables"] == ["order_id"]


async def test_invalid_agent_config_is_rejected(client):
    defaults = (await client.get(f"{API}/meta/defaults")).json()
    defaults["temperature"] = 9.9  # outside the allowed range

    response = await client.post(
        f"{API}/agents", json={"name": "Bad", "description": "", "config": defaults}
    )
    assert response.status_code == 422


# --------------------------------------------------------------------------- #
#  Credentials
# --------------------------------------------------------------------------- #


async def test_credentials_are_stored_encrypted_and_never_returned(client):
    secret = "sk-test-abcdefghijklmnop1234"
    stored = await client.put(
        f"{API}/admin/credentials",
        json={"provider": "deepgram", "secret": secret, "label": "Test key"},
    )
    assert stored.status_code == 200

    body = stored.json()
    assert body["configured"] is True
    assert body["hint"].endswith("1234")
    assert secret not in stored.text, "the plaintext secret must never be returned"

    listing = (await client.get(f"{API}/admin/credentials")).json()
    assert secret not in str(listing)

    entry = next(e for e in listing if e["provider"] == "deepgram")
    assert entry["configured"] is True
    # The catalogue lists unconfigured providers too, so the UI can offer them.
    assert any(e["configured"] is False for e in listing)

    assert (await client.delete(f"{API}/admin/credentials/deepgram")).status_code == 204


async def test_a_deepgram_key_is_all_the_stt_backup_needs(client, monkeypatch):
    for name in ("SARVAM_API_KEY", "DEEPGRAM_API_KEY", "ASSEMBLYAI_API_KEY"):
        monkeypatch.delenv(name, raising=False)

    async def store(provider):
        stored = await client.put(
            f"{API}/admin/credentials", json={"provider": provider, "secret": "vault-secret"}
        )
        assert stored.status_code == 200

    async def warnings():
        health = (await client.get(f"{API}/meta/health")).json()["warnings"]
        agent = (await client.get(f"{API}/agents/{agent_id}")).json()["warnings"]
        return health, agent

    for provider in ("sarvam", "groq"):
        await store(provider)
    # Saved with no backup in its own chain.
    config = AgentConfig(name="One ear").model_dump(mode="json")
    config["stt"]["links"] = config["stt"]["links"][:1]
    created = await client.post(f"{API}/agents", json={"name": "One ear", "config": config})
    agent_id = created.json()["id"]
    for (warning,) in await warnings():
        assert (warning["code"], warning["provider"]) == ("stt_backup_needs_key", "Sarvam AI")

    await store("deepgram")
    assert await warnings() == ([], [])
    for provider in ("sarvam", "groq", "deepgram"):
        await client.delete(f"{API}/admin/credentials/{provider}")


async def test_unknown_provider_credential_is_rejected(client):
    response = await client.put(
        f"{API}/admin/credentials", json={"provider": "not-a-real-provider", "secret": "x"}
    )
    assert response.status_code == 400
    assert "not a registered provider" in response.json()["detail"]


# --------------------------------------------------------------------------- #
#  Calls & analytics
# --------------------------------------------------------------------------- #


async def test_call_listing_paginates(client):
    response = await client.get(f"{API}/calls", params={"limit": 5})
    assert response.status_code == 200
    body = response.json()
    assert body["limit"] == 5
    assert len(body["items"]) <= 5


@pytest.mark.usefixtures("gate_open")
async def test_launching_a_call_records_a_dispatch_failure(client, monkeypatch):
    """A carrier rejection must be recorded on the call, not raised as a 500.

    Dispatch is stubbed out unconditionally. This test previously relied on
    telephony being unconfigured in the test environment - which meant that the
    moment a developer added real LiveKit and SIP credentials to .env, running
    the suite would place a genuine outbound call to the number below. A test
    must never be able to dial a real phone.
    """
    from control_plane.scheduler import dialer
    from control_plane.services.telephony import TelephonyError

    async def refuse(*args, **kwargs):
        raise TelephonyError("carrier rejected the call (simulated)")

    monkeypatch.setattr(dialer, "place_call", refuse)

    agents = (await client.get(f"{API}/agents")).json()
    if not agents:
        pytest.skip("no agents seeded")

    # The launcher refuses agents with no usable provider before it ever
    # dispatches, so without a credential this would assert on the readiness
    # error and never reach the carrier rejection it exists to test. The default
    # chains are Sarvam for STT/TTS and Groq for the LLM, so those two keys
    # make the agent runnable.
    for provider, secret in (("groq", "gsk-test-key"), ("sarvam", "sv-test-key")):
        stored = await client.put(
            f"{API}/admin/credentials", json={"provider": provider, "secret": secret}
        )
        assert stored.status_code == 200, stored.text

    response = await client.post(
        f"{API}/calls",
        json={"agent_id": agents[0]["id"], "phone_number": "+919800055123"},
    )

    assert response.status_code == 201
    await run_dials(response.json()["id"])
    body = (await client.get(f"{API}/calls/{response.json()['id']}")).json()
    assert body["status"] == "failed"
    assert body["error"] == "The call could not be made. Please try again later."
    async with system_session() as session:
        kept = await session.execute(select(BriefAttempt.error).where(BriefAttempt.call_id == body["id"]))
    assert "simulated" in kept.scalar_one(), "the carrier's words are kept for us"


async def test_invalid_phone_number_is_rejected(client):
    agents = (await client.get(f"{API}/agents")).json()
    if not agents:
        pytest.skip("no agents seeded")

    response = await client.post(
        f"{API}/calls", json={"agent_id": agents[0]["id"], "phone_number": "12345"}
    )
    assert response.status_code == 400
    assert "ten digits" in response.json()["detail"]


async def test_analytics_endpoints_return_shaped_data(client):
    overview = (await client.get(f"{API}/analytics/overview")).json()
    for key in ("calls_total", "success_rate", "total_cost", "avg_latency_ms", "live_calls"):
        assert key in overview

    assert isinstance((await client.get(f"{API}/analytics/timeseries")).json(), list)

    breakdown = (await client.get(f"{API}/analytics/breakdown")).json()
    for key in ("outcomes", "sentiment", "languages", "agents", "providers"):
        assert key in breakdown

    latency = (await client.get(f"{API}/analytics/latency")).json()
    assert "stages" in latency and "response_ms" in latency["stages"]


async def test_monitor_active_is_empty_without_live_calls(client):
    data = (await client.get(f"{API}/monitor/active")).json()
    assert data["count"] == 0


# --------------------------------------------------------------------------- #
#  CRM and inbound
# --------------------------------------------------------------------------- #


async def _dental_agent(client) -> str:
    """An agent with a capture schema, i.e. one that shapes the CRM."""
    config = AgentConfig(
        name="Dental Front Desk",
        goal="Book the caller in for an appointment.",
        capture_fields=[
            {"name": "patient_name", "type": "string", "maps_to": "name"},
            {"name": "reason_for_visit", "type": "enum",
             "options": ["checkup", "cleaning", "pain", "emergency"]},
            {"name": "preferred_date", "type": "date"},
            {"name": "is_new_patient", "type": "boolean"},
        ],
    )
    created = await client.post(
        f"{API}/agents",
        json={"name": "Dental Front Desk", "config": config.model_dump(mode="json")},
    )
    assert created.status_code == 201, created.text
    return created.json()["id"]


async def test_capture_schema_survives_a_config_round_trip(client):
    """The CRM's shape lives on the agent, so it must persist and re-validate."""
    agent_id = await _dental_agent(client)
    stored = (await client.get(f"{API}/agents/{agent_id}")).json()

    fields = stored["config"]["capture_fields"]
    assert [f["name"] for f in fields] == [
        "patient_name", "reason_for_visit", "preferred_date", "is_new_patient"
    ]
    # Labels are derived, not stored by the caller.
    assert fields[0]["label"] == "Patient Name"
    assert fields[1]["options"] == ["checkup", "cleaning", "pain", "emergency"]

    # And the whole thing must still satisfy the engine's own model.
    AgentConfig.model_validate(stored["config"])


@pytest.mark.usefixtures("gate_open")
async def test_inbound_call_routes_to_the_assigned_agent(client):
    agent_id = await _dental_agent(client)

    registered = await client.post(
        f"{API}/admin/numbers",
        json={"e164": "+14155550111", "label": "Clinic main line", "agent_id": agent_id},
    )
    assert registered.status_code == 201, registered.text

    resolved = await client.post(
        RESOLVE,
        headers=SERVICE,
        json={
            "dialled": "+14155550111",
            "caller": "+14155559999",
            "room_name": "inbound-test-1",
        },
    )
    assert resolved.status_code == 200, resolved.text
    body = resolved.json()
    plan = body["plan"]

    assert plan["direction"] == "inbound"
    assert plan["agent_config"]["name"] == "Dental Front Desk"
    assert plan["metadata"]["dialled_number"] == "+14155550111"
    assert plan["phone"] == "+14155559999"
    # Provider keys are fetched separately, never sent with the routing answer.
    assert "credentials" not in body and "credentials" not in plan

    # A first-time caller is still a contact - that is what makes the next call
    # a returning one.
    contacts = (await client.get(f"{API}/contacts", params={"search": "+14155559999"})).json()
    assert contacts["total"] == 1

    call = (await client.get(f"{API}/calls/{body['call_id']}")).json()
    assert call["direction"] == "inbound"
    assert call["phone_number"] == "+14155559999"


async def test_inbound_to_an_unassigned_number_is_refused(client):
    """Answering with an arbitrary agent would leak across customers."""
    await client.post(f"{API}/admin/numbers", json={"e164": "+14155550222", "label": "Unassigned"})

    refused = await client.post(
        RESOLVE,
        headers=SERVICE,
        json={"dialled": "+14155550222", "caller": "+14155559999", "room_name": "r"},
    )
    assert refused.status_code == 409
    assert "no agent assigned" in refused.json()["detail"]

    unknown = await client.post(
        RESOLVE,
        headers=SERVICE,
        json={"dialled": "+14155550333", "caller": "+14155559999", "room_name": "r"},
    )
    assert unknown.status_code == 409


@pytest.mark.usefixtures("gate_open")
async def test_repeat_callers_resolve_to_one_contact_with_a_timeline(client):
    agent_id = await _dental_agent(client)
    await client.post(
        f"{API}/admin/numbers", json={"e164": "+14155550444", "agent_id": agent_id}
    )

    call_ids = []
    for i in range(3):
        body = (
            await client.post(
                RESOLVE,
                headers=SERVICE,
                json={
                    "dialled": "+14155550444",
                    "caller": "+14155557777",
                    "room_name": f"inbound-repeat-{i}",
                },
            )
        ).json()
        call_ids.append(body["call_id"])

    # Three calls, one person.
    listed = (await client.get(f"{API}/contacts", params={"search": "+14155557777"})).json()
    assert listed["total"] == 1

    contact = listed["items"][0]
    detail = (await client.get(f"{API}/contacts/{contact['id']}")).json()
    assert len(detail["calls"]) == 3
    assert {c["id"] for c in detail["calls"]} == set(call_ids)
    assert all(c["direction"] == "inbound" for c in detail["calls"])

    # The timeline carries the agent's field labels so the UI is not stuck
    # rendering raw keys.
    labels = {f["name"]: f["label"] for f in detail["field_schema"]}
    assert labels["reason_for_visit"] == "Reason For Visit"


@pytest.mark.usefixtures("gate_open")
async def test_do_not_call_blocks_an_outbound_dial(client):
    agent_id = await _dental_agent(client)
    await client.put(f"{API}/admin/credentials", json={"provider": "openai", "secret": "sk-x"})

    resolved = (
        await client.post(
            RESOLVE,
            headers=SERVICE,
            json={"dialled": "+14155550111", "caller": "+14155558888", "room_name": "dnc"},
        )
    ).json()
    contact_id = (
        await client.get(f"{API}/contacts", params={"search": "+14155558888"})
    ).json()["items"][0]["id"]

    flagged = await client.patch(f"{API}/contacts/{contact_id}", json={"do_not_call": True})
    assert flagged.status_code == 200
    assert flagged.json()["stage"] == "do_not_call"

    blocked = await client.post(
        f"{API}/calls", json={"agent_id": agent_id, "phone_number": "+14155558888"}
    )
    assert blocked.status_code == 400
    assert "do-not-call" in blocked.json()["detail"]
    assert resolved["call_id"]


@pytest.mark.usefixtures("gate_open")
async def test_launching_to_a_contact_with_typed_fields_stringifies_variables(client):
    """Captured fields are JSON-typed (int/bool/float); prompt variables are str.

    Feeding a contact's numeric/boolean captured fields back as variables used
    to fail `dict[str, str]` validation inside `launch()`, so every follow-up
    call to that contact crashed before dialling.
    """
    agent_id = await _dental_agent(client)
    await client.put(f"{API}/admin/credentials", json={"provider": "openai", "secret": "sk-x"})
    await client.post(f"{API}/admin/numbers", json={"e164": "+14155550666", "agent_id": agent_id})
    await client.post(
        RESOLVE,
        headers=SERVICE,
        json={"dialled": "+14155550666", "caller": "+14155557070", "room_name": "typed"},
    )
    contact_id = (
        await client.get(f"{API}/contacts", params={"search": "+14155557070"})
    ).json()["items"][0]["id"]
    patched = await client.patch(
        f"{API}/contacts/{contact_id}",
        json={"fields": {"age": 42, "is_new_patient": True, "balance": 12.5, "note": None}},
    )
    assert patched.status_code == 200, patched.text

    response = await client.post(
        f"{API}/calls",
        json={
            "agent_id": agent_id,
            "phone_number": "+14155557070",
            "variables": {"visits": 3},
        },
    )

    assert response.status_code == 201, response.text
    assert response.json()["status"] != "failed", response.json()
    from control_plane.db.models import Call
    from tests.db import system_session

    async with system_session() as session:
        plan = (await session.get(Call, response.json()["id"])).call_metadata["plan"]
    variables = plan["variables"]
    assert variables["age"] == "42"
    assert variables["is_new_patient"] == "true"
    assert variables["balance"] == "12.5"
    assert variables["visits"] == "3"
    assert "note" not in variables
    assert all(isinstance(v, str) for v in variables.values()), variables
    assert plan["agent_config"]["variables"] == variables


@pytest.mark.usefixtures("gate_open")
async def test_launch_variable_precedence_is_agent_contact_call_override(client):
    """``overrides.variables`` used to be overwritten by the merged variables."""
    agent_id = await _dental_agent(client)
    agent = (await client.get(f"{API}/agents/{agent_id}")).json()
    config = {**agent["config"], "variables": {"a": "agent", "b": "agent", "c": "agent", "d": "agent"}}
    updated = await client.patch(f"{API}/agents/{agent_id}", json={"config": config})
    assert updated.status_code == 200, updated.text
    await client.put(f"{API}/admin/credentials", json={"provider": "openai", "secret": "sk-x"})

    from control_plane.db.models import Agent, Call
    from control_plane.services import contacts
    from tests.db import system_session

    async with system_session() as session:
        workspace_id = (await session.get(Agent, agent_id)).workspace_id
        contact = await contacts.resolve(session, "+14155557171", workspace_id=workspace_id)
        contact.fields = {"b": 2, "c": 2, "d": 2}

    response = await client.post(
        f"{API}/calls",
        json={
            "agent_id": agent_id,
            "phone_number": "+14155557171",
            "variables": {"c": 3, "d": 3, "a": None},
            "overrides": {"variables": {"d": 4}, "temperature": 0.1},
        },
    )
    assert response.status_code == 201, response.text
    expected = {"a": "agent", "b": "2", "c": "3", "d": "4"}
    async with system_session() as session:
        plan = (await session.get(Call, response.json()["id"])).call_metadata["plan"]
    sent = plan["agent_config"]
    assert {k: sent["variables"][k] for k in expected} == expected
    assert plan["variables"] == sent["variables"]
    assert sent["temperature"] == 0.1


@pytest.mark.usefixtures("gate_open")
async def test_inbound_variables_are_coerced_and_carry_the_contact_timezone(client):
    agent_id = await _dental_agent(client)
    await client.post(f"{API}/admin/numbers", json={"e164": "+14155550987", "agent_id": agent_id})
    ring = {"dialled": "+14155550987", "caller": "+14155557272", "room_name": "coerce-1"}
    await client.post(RESOLVE, headers=SERVICE, json=ring)
    contact_id = (
        await client.get(f"{API}/contacts", params={"search": "+14155557272"})
    ).json()["items"][0]["id"]
    await client.patch(f"{API}/contacts/{contact_id}", json={"fields": {"age": 42, "vip": True}})

    from control_plane.db.models import Contact
    from tests.db import system_session

    async with system_session() as session:
        (await session.get(Contact, contact_id)).timezone = "Asia/Dubai"

    body = (
        await client.post(RESOLVE, headers=SERVICE, json={**ring, "room_name": "coerce-2"})
    ).json()["plan"]
    assert body["variables"]["age"] == "42"
    assert body["variables"]["vip"] == "true"
    assert body["agent_config"]["variables"] == body["variables"]
    assert body["metadata"]["timezone"] == "Asia/Dubai"


@pytest.mark.usefixtures("gate_open")
async def test_contact_edits_merge_rather_than_replace_captured_fields(client):
    agent_id = await _dental_agent(client)
    await client.post(f"{API}/admin/numbers", json={"e164": "+14155550555", "agent_id": agent_id})
    await client.post(
        RESOLVE,
        headers=SERVICE,
        json={"dialled": "+14155550555", "caller": "+14155556666", "room_name": "merge"},
    )
    contact_id = (
        await client.get(f"{API}/contacts", params={"search": "+14155556666"})
    ).json()["items"][0]["id"]

    await client.patch(f"{API}/contacts/{contact_id}", json={"fields": {"insurance": "Star"}})
    after = (
        await client.patch(f"{API}/contacts/{contact_id}", json={"fields": {"allergy": "latex"}})
    ).json()

    # The second edit must not have dropped the first.
    assert after["fields"] == {"insurance": "Star", "allergy": "latex"}


async def test_pipeline_counts_every_stage(client):
    data = (await client.get(f"{API}/contacts/pipeline")).json()
    for stage in ("new", "contacted", "qualified", "booked", "won", "lost", "do_not_call"):
        assert stage in data["stages"]
    assert data["total"] >= 1


@pytest.mark.usefixtures("gate_open")
async def test_dental_template_produces_a_working_receptionist(client):
    """The whole owner journey: pick a template, answer questions, be live."""
    catalogue = (await client.get(f"{API}/meta/templates")).json()
    dental = next(t for t in catalogue if t["id"] == "dental_clinic")

    # The wizard must be answerable by a business owner - no jargon, and only
    # a couple of required questions.
    required = [q for q in dental["setup_questions"] if q["required"]]
    assert len(required) <= 3, "too many required questions to be a ten-minute setup"
    assert dental["captures"], "a template with no capture fields builds no CRM"

    config = (
        await client.post(
            f"{API}/meta/templates/dental_clinic/build",
            json={
                "business_name": "Smile Dental Care",
                "opening_hours": "Monday to Saturday, 9am to 7pm",
                "location": "12 MG Road, Bengaluru",
            },
        )
    ).json()

    created = await client.post(
        f"{API}/agents", json={"name": config["name"], "config": config}
    )
    assert created.status_code == 201, created.text
    agent_id = created.json()["id"]

    # The prompt the model actually receives must have no placeholders left in
    # it - an unsubstituted {{business_name}} gets spoken aloud to the caller.
    preview = (await client.post(f"{API}/agents/preview-prompt", json=config)).json()
    assert "{{" not in preview["prompt"]
    assert "Smile Dental Care" in preview["prompt"]
    assert preview["unresolved_variables"] == []
    # The greeting is the very first thing a caller hears, so the preview must
    # show it substituted rather than as a template.
    assert preview["first_message"] == "Good day, Smile Dental Care, how can I help you?"

    # The template pins the stack we actually run, so those are the keys an
    # inbound call needs. Without them the resolve correctly refuses rather
    # than answering into silence.
    for provider in ("deepgram", "groq"):
        await client.put(
            f"{API}/admin/credentials", json={"provider": provider, "secret": f"test-{provider}"}
        )
    # Re-fetched, not read off the creation response: readiness is a function
    # of the credentials that exist *now*, and those were added just above.
    fresh = (await client.get(f"{API}/agents/{agent_id}")).json()
    assert fresh["ready"] is True, fresh["missing_credentials"]

    await client.post(f"{API}/admin/numbers", json={"e164": "+14155550777", "agent_id": agent_id})
    resolved = await client.post(
        RESOLVE,
        headers=SERVICE,
        json={
            "dialled": "+14155550777",
            "caller": "+14155551212",
            "room_name": "inbound-dental",
        },
    )
    assert resolved.status_code == 200, resolved.text
    body = resolved.json()

    # The capture schema reaches the worker, which is what makes post-call
    # analysis fill the CRM rather than emit free-form JSON.
    names = [f["name"] for f in body["plan"]["agent_config"]["capture_fields"]]
    assert "patient_name" in names and "reason_for_visit" in names

    contact_id = (
        await client.get(f"{API}/contacts", params={"search": "+14155551212"})
    ).json()["items"][0]["id"]
    detail = (await client.get(f"{API}/contacts/{contact_id}")).json()
    labels = {f["name"]: f["label"] for f in detail["field_schema"]}
    assert labels["patient_name"] == "Patient name"
    assert labels["is_urgent"] == "Urgent"


async def test_template_build_rejects_an_unknown_id(client):
    response = await client.post(f"{API}/meta/templates/nope/build", json={})
    assert response.status_code == 404


@pytest.mark.usefixtures("gate_open")
async def test_inbound_matches_however_the_carrier_formats_the_number(client):
    """Carriers disagree about the leading + and the country code.

    An exact-match lookup rejects the call as unroutable, and the caller hears
    silence - indistinguishable from the number not being configured at all.
    """
    agent_id = await _dental_agent(client)
    for provider in ("deepgram", "groq"):
        await client.put(
            f"{API}/admin/credentials", json={"provider": provider, "secret": f"test-{provider}"}
        )
    await client.post(f"{API}/admin/numbers", json={"e164": "+918071582859", "agent_id": agent_id})

    for dialled in ("+918071582859", "918071582859", "08071582859", "8071582859"):
        response = await client.post(
            RESOLVE,
            headers=SERVICE,
            json={"dialled": dialled, "caller": "+919120991471", "room_name": f"fmt-{dialled}"},
        )
        assert response.status_code == 200, f"{dialled!r} was not matched: {response.text}"
        assert response.json()["plan"]["metadata"]["dialled_number"]

    # A genuinely unknown number must still be refused.
    unknown = await client.post(
        RESOLVE,
        headers=SERVICE,
        json={"dialled": "+442071234567", "caller": "+919120991471", "room_name": "nope"},
    )
    assert unknown.status_code == 409


async def test_deleting_a_campaign_and_agent_keeps_their_briefs(client):
    """A draft brief outlives its campaign and agent (ON DELETE SET NULL).

    The session commits after the handler returned, so a foreign-key violation
    here used to surface as a 204 whose delete was silently rolled back.
    """
    from control_plane.db.models import CallBrief, Campaign
    from tests.db import system_session

    agent_id = await _dental_agent(client)
    async with system_session() as session:
        campaign = Campaign(workspace_id="default", name="Recall", agent_id=agent_id)
        session.add(campaign)
        await session.flush()
        brief = CallBrief(
            workspace_id="default",
            kind="campaign",
            campaign_id=campaign.id,
            agent_id=agent_id,
            target_phone="+919800000042",
        )
        session.add(brief)
        await session.flush()
        campaign_id, brief_id = campaign.id, brief.id

    assert (await client.delete(f"{API}/campaigns/{campaign_id}")).status_code == 204
    assert (await client.get(f"{API}/campaigns/{campaign_id}")).status_code == 404
    assert (await client.delete(f"{API}/agents/{agent_id}")).status_code == 204
    assert (await client.get(f"{API}/agents/{agent_id}")).status_code == 404

    async with system_session() as session:
        kept = await session.get(CallBrief, brief_id)
        assert kept is not None
        assert (kept.campaign_id, kept.agent_id) == (None, None)
