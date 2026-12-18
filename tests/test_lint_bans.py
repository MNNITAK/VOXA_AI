"""The lint bans catch what they claim to, and the repository passes them (ARCHITECTURE §6.8, §14)."""

from __future__ import annotations

from pathlib import Path

import pytest

from control_plane.tenancy.platform import ALLOWED_MODULES
from scripts import lint_bans
from scripts.lint_bans import Violation, check, check_source

TABLES = {"calls", "agents"}


def rules(source: str, path: str) -> list[str]:
    return [v.rule for v in check_source(source, path, TABLES)]


def test_repository_passes() -> None:
    violations, stale = check()
    assert violations == []
    assert stale == [], "fixed code: delete these entries from EXCEPTIONS"


@pytest.mark.parametrize(
    ("rule", "path", "source"),
    [
        ("sip-dial", "worker/agent.py", "async def f(c): await c.sip.create_sip_participant(r)"),
        ("sip-dial", "scripts/x.py", "from livekit.protocol.sip import CreateSIPParticipantRequest"),
        ("sip-dial", "core/engine/x.py", "post(base + '/twirp/livekit.SIP/CreateSIPParticipant')"),
        ("sip-dial", "a_new_package/x.py", "getattr(c.sip, 'create_sip_participant')(r)"),
        ("sip-transfer", "control_plane/api/calls.py", "c.sip.transfer_sip_participant(r)"),
        ("place-call", "control_plane/api/calls.py", "telephony.place_call(p, plan, j)"),
        ("place-call", "control_plane/personal/x.py", "from t import place_call as ring"),
        ("place-call", "control_plane/scheduler/jobs.py", "t.place_call(p, plan, j)"),
        ("dial-permit", "control_plane/scheduler/dialer.py", "issue_permit(phone=p)"),
        ("platform-read", "control_plane/api/calls.py", "platform.platform_read()"),
        ("provider-chain", "control_plane/leads/x.py", "registry.build_llm_chain(c, r)"),
        ("session-get", "control_plane/api/x.py", "async def f(): await session.get(Call, i)"),
        ("session-get", "control_plane/api/x.py", "async def f(): await s.get(models.Call, i)"),
        ("raw-sql", "control_plane/leads/x.py", "from sqlalchemy import text\ntext('SELECT 1 FROM calls')"),
        ("raw-sql", "control_plane/leads/x.py", "from sqlalchemy import text as t\nt(f'SELECT {x}')"),
        ("raw-sql", "scripts/x.py", "import sqlalchemy as sa\nsa.text('DELETE FROM agents')"),
        ("raw-sql", "scripts/x.py", "conn.exec_driver_sql('DELETE FROM agents')"),
        ("sql-now", "control_plane/scheduler/claim.py", "q = 'SELECT 1 WHERE due <= now()'"),
        ("sql-now", "control_plane/scheduler/x.py", "select(B).where(B.due <= func.now())"),
        ("sql-now", "control_plane/jobs/x.py", "sa.func.current_timestamp()"),
    ],
)
def test_banned(rule: str, path: str, source: str) -> None:
    assert rule in rules(source, path)


@pytest.mark.parametrize(
    ("path", "source"),
    [
        ("control_plane/services/telephony.py", "c.sip.create_sip_participant(r)"),
        ("worker/transport.py", "c.sip.transfer_sip_participant(r)"),
        ("control_plane/scheduler/dialer.py", "t.place_call(p, plan, j)"),
        ("control_plane/sim/runner.py", "t.place_call(p, plan, j)"),
        ("control_plane/sim/runner.py", "class Fake:\n    async def place_call(self): ..."),
        ("control_plane/other.py", '"""Explains place_call"""\nx = 1'),
        ("control_plane/compliance/costguard.py", "platform_read()"),
        ("control_plane/tenancy/guard.py", "from x import in_platform_read"),
        ("core/engine/session.py", "registry.build_llm_chain(c, r)"),
        ("control_plane/metering/llm.py", "registry.build_llm_chain(c, r)"),
        ("control_plane/api/x.py", "os.environ.get(KEY)\npayload.get('a')\ncache.get(call_id)"),
        ("control_plane/services/x.py", "session.get(Call, i)"),
        ("core/x.py", "async def f(): await resp.text()"),
        ("control_plane/x.py", "from sqlalchemy import text\ntext(\"status = 'queued'\")"),
        ("control_plane/scheduler/claim.py", "from sqlalchemy import text\ntext('SELECT 1 FROM calls')"),
        ("control_plane/scheduler/x.py", "now = clock.now()"),
        ("control_plane/api/x.py", "func.now()"),
    ],
)
def test_allowed(path: str, source: str) -> None:
    assert rules(source, path) == []


def test_violation_names_the_enclosing_function() -> None:
    source = "class A:\n    async def b(self):\n        await t.place_call()\n"
    found = check_source(source, "control_plane/x.py", TABLES)
    assert [(v.line, v.function) for v in found] == [(3, "A.b")]
    assert isinstance(found[0], Violation)


def test_exceptions_cover_one_function_and_must_still_match(tmp_path: Path) -> None:
    (tmp_path / "control_plane").mkdir()
    (tmp_path / "control_plane/x.py").write_text(
        "def old(): t.place_call()\ndef new(): t.place_call()\n"
    )
    old = ("place-call", "control_plane/x.py", "old")
    gone = ("place-call", "control_plane/x.py", "gone")
    violations, stale = check(tmp_path, {old: "F2", gone: "F2"})
    assert [v.function for v in violations] == ["new"]
    assert stale == [gone]


def test_tenant_tables_come_from_the_models() -> None:
    from control_plane.db.models import Base, OptionalWorkspaceMixin, WorkspaceMixin

    expected = {
        mapper.class_.__tablename__
        for mapper in Base.registry.mappers
        if issubclass(mapper.class_, WorkspaceMixin | OptionalWorkspaceMixin)
    }
    assert lint_bans.tenant_tables(lint_bans.REPO_ROOT) == expected


def test_platform_read_allowlist_matches_the_module() -> None:
    ban = next(b for b in lint_bans.SYMBOL_BANS if b.rule == "platform-read")
    for module in ALLOWED_MODULES:
        path = module.replace(".", "/") + "/x.py"
        assert any(path.startswith(allowed) for allowed in ban.allowed if allowed.endswith("/"))
