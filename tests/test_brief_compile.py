"""From a brief to what the worker is told (ARCHITECTURE §4.4)."""

from __future__ import annotations

import logging
import os
from datetime import datetime, timezone

os.environ.setdefault("MASTER_KEY", "3Zx9Qq0j5m3Yb7c1nP8vJ4hK6sT2wR5aE9dF0gL1uI0=")

import pytest  # noqa: E402

from control_plane.briefs.compile import compile_call_plan  # noqa: E402
from control_plane.briefs.wording import DISCLOSURE, RECORDING, disclosure  # noqa: E402
from control_plane.db.models import Agent, BriefAttempt, CallBrief, PhoneNumber, Workspace  # noqa: E402
from control_plane.scheduler.dialer import Dialer  # noqa: E402
from control_plane.sim import fake_telephony  # noqa: E402
from core.briefs.contract import PERSONAL_KINDS  # noqa: E402
from core.briefs.plan import CallPlan  # noqa: E402
from core.config.languages import LANGUAGES, get, spoken_language  # noqa: E402
from core.config.schemas import AgentConfig  # noqa: E402
from core.engine.tools import BUILTIN_TOOL_CONFIGS  # noqa: E402
from tests.db import system_session  # noqa: E402
from tests.test_scheduler import _ready, attempts_of, clock, make_brief, make_workspace, status_of  # noqa: E402, F401


def compiled(*, kind="followup", purpose="service", trust="approved", registered=True, agent=None, **spec) -> CallPlan:
    phone = "+919811111111"
    body = {
        "kind": kind, "target": {"phone": phone, "name": "Meera"}, "objective": "Confirm.",
        "schedule": {"timezone": "Asia/Kolkata"}, **spec,
    }
    config = AgentConfig(
        name="Riya", transfer_number="+919800000000", max_call_duration_s=1800,
        tools=[BUILTIN_TOOL_CONFIGS["transfer_call"]], **(agent or {}),
    )
    number = PhoneNumber(
        id="n", e164="+919822222222", registered_at=datetime.now(timezone.utc) if registered else None
    )
    return compile_call_plan(
        CallBrief(id="b", workspace_id="w", target_phone=phone, spec=body),
        BriefAttempt(id="a", call_id="c"),
        Agent(config=config.model_dump(mode="json")),
        None, None, number,
        workspace=Workspace(id="w", name="Asha Dental", trust_level=trust),
        effective_purpose=purpose, max_call_seconds=900,
    )


def tools(plan: CallPlan) -> set[str]:
    return {tool["name"] for tool in plan.agent_config["tools"]}


def test_other_people_are_told_how_to_stop_the_calls():
    assert "call opt_out" in compiled().extra_context
    assert "opt_out" not in compiled(kind="wakeup", purpose="personal_self").extra_context


@pytest.mark.parametrize(
    "values,labels",
    [
        ({}, ["front_desk"]),
        ({"constraints": {"escalation_phone_id": "p"}}, ["owner", "front_desk"]),
        ({"trust": "sandbox"}, []),
        ({"registered": False}, []),
        ({"trust": "sandbox", "constraints": {"escalation_phone_id": "p"}}, ["owner"]),
        ({"kind": "wakeup", "purpose": "personal_self"}, []),
        ({"kind": "followup", "purpose": "personal_self", "trust": "sandbox"}, ["helpline"]),
    ],
)
def test_transfers_are_offered_only_where_the_call_may_go(values, labels):
    plan = compiled(**values)
    reminds = {"snooze", "reminder_done"} if plan.kind in PERSONAL_KINDS else set()
    assert plan.metadata["transfer_policy"]["labels"] == labels
    assert tools(plan) == {"end_call", "get_current_time"} | ({"transfer_call"} if labels else set()) | reminds
    assert plan.tools == [] and plan.transfer_targets == [], "the worker refuses plans that set these"


def test_escalation_says_what_is_possible():
    when = {"escalate_when": ["they are angry"]}
    assert "Escalate (transfer the call) when: they are angry" in compiled(constraints=when).extra_context
    assert "Escalate (take a message" in compiled(constraints=when, trust="sandbox").extra_context


@pytest.mark.parametrize("trust,longest", [("approved", 900), ("sandbox", 300), ("suspended", 300), (None, 300)])
def test_a_workspace_that_is_not_approved_gets_short_calls(trust, longest):
    assert compiled(trust=trust, constraints={"max_duration_s": 900}).max_duration_s == longest
    assert compiled(trust=trust, constraints={"max_duration_s": 60}).max_duration_s == 60


def test_the_disclosure_is_in_the_language_of_the_call():
    for spec in LANGUAGES:
        base = get(spoken_language(spec.code)).base
        assert base in DISCLOSURE and base in RECORDING, f"{spec.code} has no disclosure"
        said = disclosure(spec.code, name="Riya {x}", owner="Asha Dental", recording=True)
        assert "Riya {x}" in said and "Asha Dental" in said and RECORDING[base] in said
        assert "AI" in said or base in ("ar", "es", "fr", "de", "pt", "ru")
    for unknown in ("xx-YY", "", None):
        assert disclosure(unknown, name="R", owner="O", recording=False).startswith("Hello")
    assert compiled(target={"phone": "+919811111111", "language": "ta-IN"}).first_message.startswith("வணக்கம்")


async def test_a_brief_that_cannot_be_read_is_not_quoted(clock, caplog):  # noqa: F811
    caplog.set_level(logging.DEBUG)
    place = await make_workspace()
    secret = "my HIV test result"
    brief_id = await make_brief(
        place, spec={"context": {"facts": {secret: {"a": secret}}}, "capture": {"fields": [{"name": secret}]}}
    )
    with fake_telephony(clock=clock) as fake:
        await Dialer(clock=clock).drain()
        assert fake.sip_requests == []
    assert await status_of(brief_id) == ("failed", "INVALID_BRIEF")
    assert secret not in caplog.text and "INVALID_BRIEF" in caplog.text
    async with system_session() as session:
        brief = await session.get(CallBrief, brief_id)
        calls = [c.error or "" for _, c in await attempts_of(brief_id)]
    assert secret not in (brief.failure_reason or "") + "".join(calls)
