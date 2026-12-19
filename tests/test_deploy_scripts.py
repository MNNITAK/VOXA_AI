"""The operator's deploy scripts, with a stand-in for ``docker`` that records calls.

These cover the decisions: what is refused, what needs a typed answer, what is
never deleted, in which order things stop and start. The `stack` workflow runs
the same scripts against real containers.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
FAKE_DOCKER = """#!/bin/bash
echo "$*" >> "$FAKE_LOG"
case "$*" in
  *pg_restore\\ -f\\ /dev/null*) grep -q complete ;;
  *pg_dump*) printf '%s' "$FAKE_DUMP"; exit "${FAKE_DUMP_STATUS:-0}" ;;
  *"SELECT version_num"*) echo "$FAKE_REVISION" ;;
  *"to_regclass('public.alembic_version')"*) echo alembic_version ;;
  *"SELECT count(*) FROM pg_class"*) echo 12 ;;
esac
"""

_spec = importlib.util.spec_from_file_location("preflight", ROOT / "deploy" / "preflight.py")
preflight = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(preflight)

ENV = {
    "DOMAIN": "app.example.com",
    "ACME_EMAIL": "ops@example.com",
    "MASTER_KEY": "master-key-test-only",
    "POSTGRES_PASSWORD": "superuser-test-only",
    "DATABASE_URL": "postgresql+asyncpg://voxa_app:app-role-test-only@postgres:5432/voiceos",
    "MIGRATE_DATABASE_URL": "postgresql+asyncpg://voxa_owner:owner-role-test-only@postgres:5432/voiceos",
    "SERVICE_TOKEN": "service-token-test-only-000000000000",
    "PROXY_SECRET": "proxy-secret-test-only-0000000000000",
    "AUTH_ISSUER": "https://clerk.example.com",
    "NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY": "pk_live_test-only",
    "CLERK_SECRET_KEY": "sk_live_test-only",
    "LIVEKIT_URL": "wss://example.livekit.cloud",
    "LIVEKIT_API_KEY": "test-only",
    "LIVEKIT_API_SECRET": "test-only",
    "COMPOSE_FILE": "docker-compose.yml:docker-compose.prod.yml",
}


# --------------------------------------------------------------------------- #
#  preflight.py
# --------------------------------------------------------------------------- #


def test_preflight_accepts_a_complete_env() -> None:
    assert preflight.env_problems(ENV) == []
    assert preflight.env_problems({**ENV, "DOMAIN": "localhost"}) == []
    assert preflight.env_problems({**ENV, "SHARED_DID": "+918000000001"}, first=True) == []


@pytest.mark.parametrize("name", sorted(preflight.REQUIRED))
def test_preflight_names_each_missing_setting(name) -> None:
    (problem,) = preflight.env_problems({**ENV, name: ""})
    assert problem.startswith(f"{name} is missing")


@pytest.mark.parametrize(
    "change, word",
    [
        ({"API_KEY": "anything"}, "API_KEY must be deleted"),
        ({"DOMAIN": "https://app.example.com"}, "DOMAIN"),
        ({"DOMAIN": "app.example.com:443"}, "DOMAIN"),
        ({"DOMAIN": "34.93.1.1"}, "DOMAIN"),
        # The superuser, or a password that would break the SQL or the URL.
        ({"DATABASE_URL": "postgresql+asyncpg://voiceos:0123456789abcdef@postgres:5432/voiceos"}, "DATABASE_URL"),
        ({"DATABASE_URL": "postgresql+asyncpg://voxa_app:it's-a-password-00@postgres:5432/voiceos"}, "DATABASE_URL"),
        ({"SERVICE_TOKEN": "short"}, "SERVICE_TOKEN"),
        ({"PROXY_SECRET": ENV["SERVICE_TOKEN"]}, "must all be different"),
        ({"COMPOSE_FILE": ""}, "COMPOSE_FILE"),
        ({"NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY": "sk_live_swapped"}, "NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY"),
    ],
)
def test_preflight_refuses(change, word) -> None:
    problems = preflight.env_problems({**ENV, **change})
    assert len(problems) == 1 and word in problems[0]
    # Problems end up in terminals and chats.
    assert not any(value in problems[0] for value in change.values() if len(value) > 12 and "://" not in value)


def test_preflight_finds_published_ports() -> None:
    def config(**ports) -> dict:
        return {"services": {name: {"ports": value, "environment": {}} for name, value in ports.items()}}

    good = config(caddy=[{"published": "80"}, {"published": "443"}], dashboard=[])
    assert preflight.compose_problems(good) == []
    assert preflight.compose_problems(config(dashboard=[{"published": "3000", "host_ip": "127.0.0.1"}]))
    assert preflight.compose_problems(config(caddy=[{"published": "2019"}]))
    assert "ENVIRONMENT" in preflight.compose_problems(config(worker=[]))[0]


def test_preflight_reads_env_like_compose_does() -> None:
    text = "# A=1\nA=2\n B = 'x y' \nC=\"z\"\nD=a=b\nA=3\n"
    assert preflight.read_env(text) == {"A": "3", "B": "x y", "C": "z", "D": "a=b"}


# --------------------------------------------------------------------------- #
#  Shell scripts
# --------------------------------------------------------------------------- #


class Server:
    """A checkout with a .env, a backup directory and the fake docker."""

    def __init__(self, path: Path) -> None:
        self.root, self.backups, self.log = path / "voxa_ai", path / "backups", path / "docker.log"
        self.upgrade = path / "upgrade"
        bin_dir = path / "bin"
        for directory in (self.root, self.backups, bin_dir):
            directory.mkdir()
        shutil.copytree(ROOT / "deploy", self.root / "deploy")
        (self.root / "scripts" / "db").mkdir(parents=True)
        shutil.copy(ROOT / "scripts" / "db" / "bootstrap_roles.sql", self.root / "scripts" / "db")
        for name in (".gitignore", "docker-compose.yml", "docker-compose.prod.yml"):
            shutil.copy(ROOT / name, self.root)
        (self.root / ".env").write_text("".join(f"{k}={v}\n" for k, v in ENV.items()))
        (bin_dir / "docker").write_text(FAKE_DOCKER)
        (bin_dir / "docker").chmod(0o755)
        self.env = {
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(path),
            "BACKUP_DIR": str(self.backups),
            "VOXA_UPGRADE_DIR": str(self.upgrade),
            "FAKE_LOG": str(self.log),
            "FAKE_DUMP": "a complete dump",
            "FAKE_REVISION": "0013",
        }
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("commit", "-qm", "release")

    def git(self, *args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        return subprocess.run(
            ["git", *identity, *args], cwd=self.root, capture_output=True, text=True, check=True
        ).stdout.strip()

    def run(self, *command: str, answers: str = "", **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", f"deploy/{command[0]}", *command[1:]],
            cwd=self.root,
            env={**self.env, **env},
            input=answers,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
        )

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines() if self.log.exists() else []

    def backup(self, name: str, days_old: int = 0) -> Path:
        file = self.backups / name
        file.write_text("a complete dump")
        then = time.time() - days_old * 86400
        os.utime(file, (then, then))
        return file


@pytest.fixture
def server(tmp_path) -> Server:
    return Server(tmp_path)


def test_scripts_parse() -> None:
    scripts = sorted((ROOT / "deploy").glob("*.sh"))
    assert len(scripts) >= 7
    for script in scripts:
        subprocess.run(["bash", "-n", str(script)], check=True)
        assert script.name == "lib.sh" or os.access(script, os.X_OK), script


def test_every_compose_call_uses_the_production_file(server) -> None:
    (server.root / "docker-compose.override.yml").write_text("services: {}\n")
    server.run("backup.sh")
    compose = [call for call in server.calls() if call.startswith("compose")]
    assert compose
    assert all(c.startswith("compose -f docker-compose.yml -f docker-compose.prod.yml ") for c in compose)


def test_backup_is_private_and_complete(server) -> None:
    result = server.run("backup.sh")
    assert result.returncode == 0, result.stderr
    (dump,) = server.backups.iterdir()
    assert dump.name.startswith("manual-") and dump.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize(
    "fault", [{"FAKE_DUMP_STATUS": "1"}, {"FAKE_DUMP": ""}, {"FAKE_DUMP": "cut off"}], ids=str
)
def test_a_bad_backup_leaves_nothing_and_deletes_nothing(server, fault) -> None:
    old = [server.backup(f"daily-2026010{n}T000000Z.dump", days_old=100) for n in range(1, 6)]
    result = server.run("backup.sh", "daily", **fault)
    assert result.returncode != 0
    assert sorted(server.backups.iterdir()) == old


def test_retention_keeps_recent_the_newest_three_and_everything_manual(server) -> None:
    (server.root / ".env").write_text((server.root / ".env").read_text() + "BACKUP_KEEP_DAYS=14\n")
    expired = [server.backup(f"daily-2026010{n}T000000Z.dump", days_old=100) for n in range(1, 4)]
    kept = [
        server.backup("daily-20260201T000000Z.dump", days_old=10),
        server.backup("daily-20260202T000000Z.dump", days_old=9),
        server.backup("pre-deploy-20250101T000000Z.dump", days_old=400),
        server.backup("manual-20250101T000000Z.dump", days_old=400),
    ]
    assert server.run("backup.sh", "daily").returncode == 0
    assert all(file.exists() for file in kept) and not any(file.exists() for file in expired)

    for file in kept[:2]:  # nothing recent: the timer was broken for months
        os.utime(file, (0, 0))
    assert server.run("backup.sh", "manual").returncode == 0
    assert all(file.exists() for file in kept[:2])


@pytest.mark.parametrize(
    "command, answer",
    [(("restore.sh", "replace", "DUMP"), "yes\n"), (("rollback.sh",), "\n"), (("deploy.sh",), "y\n")],
    ids=["restore", "rollback", "deploy"],
)
def test_nothing_is_stopped_or_replaced_without_the_typed_word(server, command, answer) -> None:
    dump = server.backup("manual-20260101T000000Z.dump")
    release = server.git("rev-parse", "--short=12", "HEAD")
    (server.backups / "releases.tsv").write_text(f"newer\t{release}\t0013\t{dump}\n")
    (server.root / "scripts" / "claim_default_workspace.py").touch()
    (server.root / "deploy" / "preflight.py").write_text("")
    server.git("commit", "-qam", "stub preflight")
    result = server.run(*[str(dump) if part == "DUMP" else part for part in command], answers=answer)
    assert "not confirmed" in result.stderr
    changing = (" stop ", " rename", " build ", "ALTER DATABASE", "up -d --no-build --no-deps")
    assert not [call for call in server.calls() if any(word in f"{call} " for word in changing)]


def test_deploy_order_and_rollback(server) -> None:
    """Worker stops first and starts after the control plane; the backup precedes the migration."""
    (server.root / "scripts" / "claim_default_workspace.py").touch()
    (server.root / "deploy" / "preflight.py").write_text("")
    (server.root / "deploy" / "smoke.sh").write_text("")
    server.git("commit", "-qam", "stub the checks")
    release = server.git("rev-parse", "--short=12", "HEAD")
    env_file = server.root / ".env"
    env_file.write_text(env_file.read_text() + f"VOXA_RELEASE={release[::-1]}\nLOG_LEVEL=INFO\n")

    result = server.run("deploy.sh", answers="deploy\n")
    assert result.returncode == 0, result.stderr
    steps = ["build control-plane dashboard", "stop worker", "stop control-plane dashboard", "pg_dump"]
    steps += ["run --rm -T migrate"]
    steps += [f"--wait-timeout 180 {name}" for name in ("control-plane", "worker", "dashboard", "caddy")]
    calls = server.calls()
    found = [next(i for i, call in enumerate(calls) if step in call) for step in steps]
    assert found == sorted(found)
    assert f"VOXA_RELEASE={release}\n" in env_file.read_text() and "LOG_LEVEL=INFO\n" in env_file.read_text()

    # Back, with an unchanged schema: no database restore. (`git diff` needs a real commit.)
    log = server.backups / "releases.tsv"
    previous = server.git("rev-parse", "--short=12", "HEAD~1")
    log.write_text(log.read_text().replace(release[::-1], previous))
    server.log.unlink()
    result = server.run("rollback.sh", answers="rollback\n")
    assert result.returncode == 0, result.stderr
    assert f"VOXA_RELEASE={previous}\n" in env_file.read_text()
    assert not [call for call in server.calls() if "pg_restore" in call or " build " in call]
    assert "no earlier release" in server.run("rollback.sh", answers="rollback\n").stderr


def test_rollback_restores_the_dump_when_the_schema_moved(server) -> None:
    dump = server.backup("pre-deploy-20260101T000000Z.dump")
    previous = server.git("rev-parse", "--short=12", "HEAD")
    (server.backups / "releases.tsv").write_text(f"newer\t{previous}\t0013\t{dump}\n")
    result = server.run("rollback.sh", answers="rollback\nno\n", FAKE_REVISION="0014")
    assert "Type \"replace\"" in result.stdout and "not confirmed" in result.stderr
    assert not [call for call in server.calls() if " stop " in call]


def test_metadata_block_spares_dns_and_is_not_repeated(server) -> None:
    """On GCP the metadata address is also the DNS server: blocking it all would stop every call."""
    rules = server.root.parent / "rules"
    iptables = server.root.parent / "bin" / "iptables"
    iptables.write_text(
        '#!/bin/bash\nshift; op="$1"; shift\n'
        f'if [ "$op" = -C ]; then grep -qxF -- "$*" "{rules}" 2>/dev/null; else echo "$*" >> "{rules}"; fi\n'
    )
    iptables.chmod(0o755)
    for _ in range(2):
        result = server.run("block_metadata.sh", "apply")
        assert result.returncode == 0, result.stderr
    assert rules.read_text().splitlines() == [
        f"DOCKER-USER -d 169.254.169.254 -p {protocol} ! --dport 53 -j REJECT" for protocol in ("tcp", "udp")
    ]


def test_a_release_without_tenancy_is_refused(server) -> None:
    result = server.run("deploy.sh", answers="deploy\n")
    assert result.returncode != 0 and "W0-T" in result.stderr
    assert server.calls() == []


def test_first_upgrade_steps_cannot_be_skipped(server) -> None:
    for step, needed in (("build", "snapshot"), ("rehearse", "build"), ("cutover", "build"), ("start", "cutover")):
        result = server.run("first_upgrade.sh", step, answers="cutover\n")
        assert result.returncode != 0 and f"'{needed}'" in result.stderr, step
    server.upgrade.mkdir()
    (server.upgrade / "built").write_text(server.git("rev-parse", "--short=12", "HEAD"))
    assert "'rehearse'" in server.run("first_upgrade.sh", "cutover", answers="cutover\n").stderr
    assert server.calls() == []
