"""The operator's deploy scripts, with a stand-in for ``docker`` that records calls.

These cover the decisions: what is refused, what needs a typed answer, what is
never deleted, in which order things stop and start. The `stack` workflow runs
the same scripts against real containers.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
#: Keeps just enough state to notice a Postgres that is swapped or lost:
#: pg_volume is what the running Postgres mounts, volumes/ is what exists.
FAKE_DOCKER = """#!/bin/bash
tr '\\n' ' ' <<< "[$VOXA_RELEASE] $*" | sed 's/ *$//' >> "$FAKE/log"; echo >> "$FAKE/log"
pg="$(cat "$FAKE/pg_volume" 2>/dev/null)"
new=voxa_ai_voxa-pgdata
# FAKE_SIGNAL="INT regex": like Ctrl-C, reaches the script and what it runs.
group() { ps -o pgid= -p $$ | tr -d ' '; }
[ -e "$FAKE/group" ] || group > "$FAKE/group" # the script's own: its first call is `docker info`
if [ -e "$FAKE/signalled" ]; then
  [ "$(cat "$FAKE/signalled")" != "$(group)" ] || echo "$*" >> "$FAKE/exposed"
elif [ -n "$FAKE_SIGNAL" ] && grep -qE -- "${FAKE_SIGNAL#* }" <<< "$*"; then
  cat "$FAKE/group" > "$FAKE/signalled"
  # The real daemon finishes a stop that its client no longer waits for. Until
  # then the container counts as running, and `up` leaves it alone.
  case "$*" in *" stop worker")
    (trap '' INT HUP TERM; sleep "${FAKE_STOP:-3}"; rm -f "$FAKE/up/worker") </dev/null >/dev/null 2>&1 & ;;
  esac
  kill -s "${FAKE_SIGNAL%% *}" -- "-$(cat "$FAKE/group")"
  case "$*" in *" stop worker") sleep "$((${FAKE_STOP:-3} + 1))" ;; *) sleep 1 ;; esac
fi
fails() { [ -n "$FAKE_FAIL" ] && grep -qE -- "$FAKE_FAIL" <<< "$1"; }
if fails "$*"; then echo "$FAKE_ERROR" >&2; exit 1; fi
# up/ holds the release that each application container runs.
for word in "$@"; do last="$word"; done
case "$*" in
  *" up "*" --no-deps "*) echo "$VOXA_RELEASE" > "$FAKE/up/$last" ;;
  *" stop worker" | "stop "*worker) rm -f "$FAKE/up/worker" ;;
  *" stop control-plane dashboard") rm -f "$FAKE/up/control-plane" "$FAKE/up/dashboard" ;;
  "stop "*) rm -f "$FAKE/up/$last" ;;
esac
case "$*" in
  *pg_restore\\ -f\\ /dev/null*) grep -q complete ;;
  *pg_dump*) printf '%s' "${FAKE_DUMP-a complete dump}" ;;
  *"SELECT version_num"*) cat "$FAKE/revision" ;;
  *"to_regclass("*) echo yes ;;
  *"AND updated_at"*) echo "${FAKE_ACTIVE:-0}" ;;
  *"SELECT count(*) FROM pg_class"*) echo 12 ;;
  "ps "*"compose.service=postgres"*) [ -z "$pg" ] || echo PG ;;
  "ps "*"compose.service="*)
    service="$*"; service="${service##*compose.service=}"; service="${service%% *}"
    [ ! -e "$FAKE/up/$service" ] || echo "$service" ;;
  "ps "*.Ports*) echo "caddy 0.0.0.0:80->80/tcp, 0.0.0.0:443->443/tcp" ;;
  *"exec -T control-plane curl"*) printf 000 ;;
  "inspect -f {{.Config.Image}} {{if"*)
    image=voxa-ai-app; [ "$last" != dashboard ] || image=voxa-ai-dashboard
    echo "$image:$(cat "$FAKE/up/$last") healthy" ;;
  "ps "*Label*) printf 'postgres\\ncontrol-plane\\n%s' "$FAKE_EXTRA" ;;
  "ps "*) ;;
  "inspect -f {{range .Mounts"*) echo "$pg" ;;
  inspect*) echo old-image ;;
  "volume inspect "*) [ -e "$FAKE/volumes/$3" ] ;;
  "volume rm "*) rm "$FAKE/volumes/$3" ;;
  "stop "*PG*) : > "$FAKE/pg_volume" ;;
  "image ls"*) cat "$FAKE/tags" 2>/dev/null ;;
  *"run --rm -T migrate") [ ! -e "$FAKE/next_revision" ] || mv "$FAKE/next_revision" "$FAKE/revision" ;;
  *voxa-first-upgrade*" up "* | *upgrade/old*" up "*) echo voxa_ai_voiceos-pgdata > "$FAKE/pg_volume" ;;
  *" up "*postgres*) echo $new > "$FAKE/pg_volume"; touch "$FAKE/volumes/$new" ;;
esac
"""
#: The public address: everything smoke.sh asks for, unless FAIL_SMOKE is set.
FAKE_CURL = """#!/bin/bash
[ -z "$FAIL_SMOKE" ] || { case "$*" in */start) echo -n 500; exit ;; esac; }
case "$*" in
  *" -D - "*) printf 'Strict-Transport-Security: x\nX-Content-Type-Options: x\nX-Frame-Options: x\n' ;;
  *http://app.example.com/) echo -n 308 ;;
  */health | */start) echo -n 200 ;;
  */api/v1/agents) echo -n 401 ;;
  *) echo -n 404 ;;
esac
"""
#: flock(1) for macOS. The lock belongs to the open file, so the caller holds it.
FAKE_FLOCK = f"""#!{sys.executable}
import fcntl, sys
try:
    fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    sys.exit(1)
"""
NEW, OLD = "voxa_ai_voxa-pgdata", "voxa_ai_voiceos-pgdata"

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
    """A checkout with a .env, a backup directory and the stand-in docker.

    Starts as a healthy production server; ``old_setup()`` makes it the first
    deployment instead.
    """

    def __init__(self, path: Path) -> None:
        self.root, self.backups, self.fake = path / "voxa_ai", path / "backups", path / "fake"
        self.upgrade, self.bin = path / "upgrade", path / "bin"
        for directory in (self.root, self.backups, self.bin, self.fake, self.fake / "volumes", self.fake / "up"):
            directory.mkdir()
        shutil.copytree(ROOT / "deploy", self.root / "deploy")
        (self.root / "scripts" / "db").mkdir(parents=True)
        shutil.copy(ROOT / "scripts" / "db" / "bootstrap_roles.sql", self.root / "scripts" / "db")
        for name in (".gitignore", "docker-compose.yml", "docker-compose.prod.yml"):
            shutil.copy(ROOT / name, self.root)
        # Checked by its own tests, and it needs a real server.
        (self.root / "deploy" / "preflight.py").write_text("")
        (self.root / "scripts" / "claim_default_workspace.py").touch()
        self.env_file = self.root / ".env"
        self.env_file.write_text("".join(f"{k}={v}\n" for k, v in ENV.items()))
        self.tool("docker", FAKE_DOCKER)
        self.tool("curl", FAKE_CURL)
        self.tool("sudo", "#!/bin/bash\nexit 1\n")
        if shutil.which("flock") is None:
            self.tool("flock", FAKE_FLOCK)
        (self.fake / "volumes" / NEW).touch()
        (self.fake / "pg_volume").write_text(NEW)
        (self.fake / "revision").write_text("0013")
        self.env = {
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "HOME": str(path),
            "BACKUP_DIR": str(self.backups),
            "VOXA_UPGRADE_DIR": str(self.upgrade),
            "FAKE": str(self.fake),
            # Should anything get past the stand-in, it must not find a real Docker.
            "DOCKER_HOST": "unix:///nonexistent",
        }
        self.git("init", "-q")
        self.git("add", "-A")
        self.release = self.commit()

    def tool(self, name: str, script: str) -> None:
        (self.bin / name).write_text(script)
        (self.bin / name).chmod(0o755)

    def commit(self) -> str:
        self.git("commit", "-q", "--allow-empty", "-m", "release")
        return self.git("rev-parse", "--short=12", "HEAD")

    def old_setup(self) -> None:
        (self.fake / "volumes" / NEW).unlink()
        (self.fake / "volumes" / OLD).touch()
        (self.fake / "pg_volume").write_text(OLD)

    def deploy(self, answers: str = "deploy\n", **env: str) -> subprocess.CompletedProcess[str]:
        return self.run("deploy.sh", answers=answers, **env)

    @property
    def running(self) -> str:
        return next(x[13:] for x in self.env_file.read_text().splitlines() if x.startswith("VOXA_RELEASE="))

    def git(self, *args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]
        return subprocess.run(
            ["git", *identity, *args], cwd=self.root, capture_output=True, text=True, check=True
        ).stdout.strip()

    def run(self, *command: str, answers: str = "", **env: str) -> subprocess.CompletedProcess[str]:
        (self.fake / "group").unlink(missing_ok=True)
        return subprocess.run(
            ["bash", f"deploy/{command[0]}", *command[1:]],
            cwd=self.root,
            env={**self.env, **env},
            input=answers,
            capture_output=True,
            text=True,
            check=False,
            timeout=60,
            start_new_session=True,  # FAKE_SIGNAL goes to the whole process group
            # Ignored if pytest runs in the background or under nohup; bash cannot trap them then.
            preexec_fn=lambda: [signal.signal(s, signal.SIG_DFL) for s in (signal.SIGINT, signal.SIGHUP)],
        )

    def calls(self) -> list[str]:
        """What docker was asked to do, without the questions `lib.sh` always asks."""
        log = self.fake / "log"
        lines = log.read_text().splitlines() if log.exists() else []
        return [line for line in lines if line and not line.split("] ", 1)[1].startswith("info")]

    def forget_calls(self) -> None:
        (self.fake / "log").unlink(missing_ok=True)

    def backup(self, name: str, days_old: int = 0) -> Path:
        file = self.backups / name
        file.write_text("a complete dump")
        then = time.time() - days_old * 86400
        os.utime(file, (then, then))
        return file


def _ok(result: subprocess.CompletedProcess[str]) -> None:
    """The last line says why; CI shows only the first line of a failure."""
    last = (result.stderr.strip() or "no message").splitlines()[-1]
    assert result.returncode == 0, f"exit {result.returncode}: {last}\n{result.stdout}{result.stderr}"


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
    _ok(server.deploy())
    compose = [call.split("] ", 1)[1] for call in server.calls() if "] compose" in call]
    assert compose
    assert all(c.startswith("compose -f docker-compose.yml -f docker-compose.prod.yml ") for c in compose)


def test_backup_is_private_and_complete(server) -> None:
    result = server.run("backup.sh")
    _ok(result)
    (dump,) = server.backups.glob("*.dump")
    assert dump.name.startswith("manual-") and dump.stat().st_mode & 0o077 == 0


@pytest.mark.parametrize("fault", [{"FAKE_FAIL": "pg_dump"}, {"FAKE_DUMP": ""}, {"FAKE_DUMP": "cut off"}], ids=str)
def test_a_bad_backup_leaves_nothing_and_deletes_nothing(server, fault) -> None:
    old = [server.backup(f"daily-2026010{n}T000000Z.dump", days_old=100) for n in range(1, 6)]
    result = server.run("backup.sh", "daily", **fault)
    assert result.returncode != 0
    assert sorted(server.backups.glob("*.dump*")) == old


def test_retention_keeps_recent_the_newest_three_and_everything_manual(server) -> None:
    expired = [server.backup(f"daily-2026010{n}T000000Z.dump", days_old=100) for n in range(1, 4)]
    kept = [
        server.backup("daily-20260201T000000Z.dump", days_old=10),
        server.backup("daily-20260202T000000Z.dump", days_old=9),
        server.backup("pre-deploy-20250101T000000Z.dump", days_old=400),
        server.backup("manual-20250101T000000Z.dump", days_old=400),
    ]
    _ok(server.run("backup.sh", "daily"))
    assert all(file.exists() for file in kept) and not any(file.exists() for file in expired)

    for file in kept[:2]:  # nothing recent: the timer was broken for months
        os.utime(file, (0, 0))
    _ok(server.run("backup.sh", "manual"))
    assert all(file.exists() for file in kept[:2])


CHANGING = (" stop ", "ALTER DATABASE", " build ", " up ", " volume rm ", " image rm ")


@pytest.mark.parametrize(
    "command, answer",
    [(("restore.sh", "replace", "DUMP"), "yes\n"), (("rollback.sh",), "\n"), (("deploy.sh",), "y\n")],
    ids=["restore", "rollback", "deploy"],
)
def test_nothing_changes_without_the_typed_word(server, command, answer) -> None:
    _ok(server.deploy())
    server.commit()
    _ok(server.deploy())
    dump = server.backup("manual-20260101T000000Z.dump")
    server.forget_calls()
    result = server.run(*[str(dump) if part == "DUMP" else part for part in command], answers=answer)
    assert "not confirmed" in result.stderr
    assert not [call for call in server.calls() if any(word in f"{call} " for word in CHANGING)]


@pytest.mark.parametrize("command", [("deploy.sh",), ("deploy.sh", "start"), ("rollback.sh",), ("restore.sh", "test")])
@pytest.mark.parametrize("state", ["never snapshotted", "snapshotted", "rolled back", "stopped"])
def test_the_old_setup_is_never_touched_by_routine_scripts(server, command, state) -> None:
    """Starting the production Postgres would replace the live one with an empty database."""
    server.old_setup()
    server.backup("manual-20260101T000000Z.dump")
    server.env_file.write_text(server.env_file.read_text() + "VOXA_RELEASE=abc\n")
    if state in ("snapshotted", "rolled back"):
        server.upgrade.mkdir()
        (server.upgrade / "snapshot.done").touch()
    if state == "rolled back":  # the failed attempt's volume is still there
        (server.fake / "volumes" / NEW).touch()
    if state == "stopped":
        (server.fake / "pg_volume").write_text("")
    result = server.run(*command, answers="deploy\nrollback\n")
    assert result.returncode != 0 and "deploy/first_upgrade.sh" in result.stderr
    assert not [call for call in server.calls() if any(word in f"{call} " for word in CHANGING)]


STARTS = ("control-plane", "worker", "scheduler", "dashboard", "caddy")


def test_deploy_order(server) -> None:
    """Nothing dials while the worker is down; the backup precedes the migration."""
    result = server.deploy()
    _ok(result)
    steps = ["build control-plane dashboard", "stop scheduler", "stop worker"]
    steps += ["stop control-plane dashboard", "pg_dump"]
    steps += ["run --rm -T migrate"]
    steps += [f"--wait-timeout 180 {name}" for name in STARTS]
    calls = server.calls()
    found = [next(i for i, call in enumerate(calls) if step in call) for step in steps]
    assert found == sorted(found)
    assert server.running == server.release
    # The secrets stay private, and the previous version is kept.
    backup = server.root / ".env.backup"
    assert "VOXA_RELEASE" not in backup.read_text() and ENV["MASTER_KEY"] in backup.read_text()
    assert all(file.stat().st_mode & 0o077 == 0 for file in (server.env_file, backup))


def test_deploy_waits_for_calls(server) -> None:
    result = server.deploy(FAKE_ACTIVE="2")
    assert result.returncode != 0 and "2 call(s) are active" in result.stderr
    assert not [call for call in server.calls() if " build " in call or " stop " in call]


@pytest.mark.parametrize("again", ["same commit", "fix after a failed start", "two failures"])
def test_rollback_returns_to_the_last_release_that_worked(server, again) -> None:
    first = server.release
    _ok(server.deploy())
    second = server.commit()
    if again == "same commit":
        _ok(server.deploy())
        _ok(server.deploy())
    else:
        assert server.deploy(FAIL_SMOKE="1").returncode != 0
        second = server.commit()
        assert (server.deploy(FAIL_SMOKE="1") if again == "two failures" else server.deploy()).returncode in (0, 1)
    assert server.running == second

    server.forget_calls()
    result = server.run("rollback.sh", answers="rollback\n")
    _ok(result)
    assert server.running == first
    # The schema did not change, so no data goes back.
    assert not [call for call in server.calls() if "pg_restore" in call or " build " in call]
    # And what was rolled back is not offered as the next way back.
    assert "no earlier release" in server.run("rollback.sh", answers="rollback\n").stderr


def test_a_rollback_stops_what_the_older_release_does_not_know(server) -> None:
    """Its scheduler would go on dialling."""
    compose = server.root / "docker-compose.yml"
    new = compose.read_text()
    _ok(server.deploy())
    (server.fake / "up" / "dialler").write_text("x")
    server.commit()
    _ok(server.deploy())
    _ok(server.run("rollback.sh", answers="rollback\n", FAKE_EXTRA="dialler\n"))
    assert "[" + server.release + "] stop dialler" in server.calls()

    compose.write_text(new + "# a release with other compose files\n")
    server.git("add", "-A")
    server.commit()
    _ok(server.deploy())
    server.forget_calls()
    told = server.run("rollback.sh", answers="rollback\n", FAKE_EXTRA="dialler\n").stderr
    assert "git switch --detach" in told and told.rstrip().endswith("stop dialler")
    assert "dialler" not in server.run("rollback.sh", answers="rollback\n").stderr
    assert not [call for call in server.calls() if " stop " in call]


def test_rollback_restores_the_dump_from_before_the_schema_change(server) -> None:
    """Also when the deploy right before the rollback was a second try on the new schema."""
    _ok(server.deploy())
    first = server.running
    server.commit()
    (server.fake / "next_revision").write_text("0014")
    assert server.deploy(FAIL_SMOKE="1").returncode != 0
    before_change = sorted(server.backups.glob("pre-deploy-*"))[-1]
    time.sleep(1.1)  # dumps are named to the second
    server.commit()
    server.deploy(FAIL_SMOKE="1")
    server.forget_calls()
    result = server.run("rollback.sh", answers="rollback\nno\n")
    assert str(before_change) in result.stdout and "not confirmed" in result.stderr
    assert not [call for call in server.calls() if " stop " in call]
    _ok(server.run("rollback.sh", answers="rollback\nreplace\n"))
    assert server.running == first


def test_a_failed_backup_brings_the_running_release_back(server) -> None:
    _ok(server.deploy())
    server.commit()
    server.forget_calls()
    result = server.deploy(FAKE_FAIL="pg_dump")
    assert result.returncode != 0
    assert "CALLS ARE DOWN" in result.stderr and "was started again" in result.stderr
    started = [call for call in server.calls() if "--wait-timeout" in call]
    assert len(started) == len(STARTS) and all(call.startswith(f"[{server.release}]") for call in started)
    assert server.running == server.release
    assert not [call for call in server.calls() if " migrate" in call]


@pytest.mark.parametrize(
    "fault, advice",
    [("run --rm -T migrate$", "deploy/rollback.sh"), ("pg_dump|wait-timeout", "deploy/deploy.sh start")],
)
def test_a_failed_deploy_says_calls_are_down_and_what_to_do(server, fault, advice) -> None:
    _ok(server.deploy())
    server.commit()
    result = server.deploy(FAKE_FAIL=fault)
    assert result.returncode != 0
    assert "CALLS ARE DOWN" in result.stderr and advice in result.stderr.splitlines()[-1]


def test_only_one_deploy_or_backup_at_a_time(server) -> None:
    import fcntl

    with (server.backups / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        result = server.deploy()
        assert "is running" in result.stderr
        assert not [call for call in server.calls() if " up " in call or " stop " in call]
    _ok(server.deploy())


def test_root_and_users_without_docker_are_refused(server) -> None:
    result = server.deploy(FAKE_FAIL="^info", FAKE_ERROR="permission denied while trying to connect")
    assert result.returncode != 0 and "usermod -aG docker" in result.stderr
    result = server.deploy(FAKE_FAIL="^info", FAKE_ERROR="Cannot connect to the Docker daemon")
    assert result.returncode != 0 and "usermod" not in result.stderr
    assert "Cannot connect to the Docker daemon" in result.stderr and "systemctl status docker" in result.stderr
    server.tool("id", '#!/bin/bash\n[ "$1" = -u ] && echo 0 || echo root\n')
    result = server.deploy()
    assert result.returncode != 0 and "do not run this as root" in result.stderr


def test_a_full_disk_stops_a_backup_and_a_restore(server) -> None:
    dump = server.backup("manual-20260101T000000Z.dump")
    server.tool("df", '#!/bin/bash\nprintf "x\\nfs 1 1 51200 1%% /\\n"\n')
    for command in (("backup.sh",), ("restore.sh", "test", str(dump))):
        result = server.run(*command)
        assert result.returncode != 0 and "only 50 MB are free" in result.stderr
    assert list(server.backups.glob("*.dump")) == [dump]


def test_pruning_keeps_what_a_rollback_needs(server) -> None:
    _ok(server.deploy())
    first = server.running
    second = server.commit()
    (server.fake / "next_revision").write_text("0014")
    # The only dump with the old schema, pushed out of the newest five.
    (server.fake / "tags").write_text(f"{first}\n{second}\n{'a' * 12}\nlocal\n")
    others = [server.backup(f"pre-deploy-2099010{n}T000000Z.dump") for n in range(1, 6)]
    expired = server.backup("pre-deploy-20250101T000000Z.dump", days_old=40)
    _ok(server.deploy())
    needed = max(server.backups.glob("pre-deploy-202[6-8]*"))
    os.utime(needed, (0, 0))
    removed = [call for call in server.calls() if "image rm" in call]
    assert len(removed) == 2 and all(call.endswith("a" * 12) for call in removed)
    assert not expired.exists() and all(file.exists() for file in others)
    _ok(server.deploy())
    assert needed.exists()


@pytest.mark.parametrize("checked_again", [True, False])
def test_a_release_whose_check_passed_later_is_a_way_back(server, checked_again) -> None:
    """A good; B migrates and fails its check, which passes when repeated; then C."""
    first = server.release
    _ok(server.deploy())
    second = server.commit()
    (server.fake / "next_revision").write_text("0014")
    result = server.deploy(FAIL_SMOKE="1")
    assert result.returncode != 0 and "deploy/smoke.sh" in result.stderr.splitlines()[-1]
    if checked_again:
        _ok(server.run("smoke.sh"))
    third = server.commit()
    (server.fake / "tags").write_text(f"{first}\n{second}\n{third}\n")
    _ok(server.deploy())
    # It served calls until now, whatever its check said.
    assert not [call for call in server.calls() if "image rm" in call and second in call]

    result = server.run("rollback.sh", answers="rollback\n")
    if checked_again:
        _ok(result)
        assert server.running == second and "restore.sh" not in result.stdout
    else:
        assert f"{second} was deployed in between" in result.stdout


def test_smoke_records_only_the_release_that_runs(server) -> None:
    _ok(server.deploy())
    good = (server.backups / "good.tsv").read_text()
    env = server.env_file.read_text()
    server.env_file.write_text(env.replace(server.release, "b" * 12))
    result = server.run("smoke.sh")
    assert result.returncode != 0 and "worker runs release" in result.stderr
    assert (server.backups / "good.tsv").read_text() == good


SIGNALS = {"INT": 130, "HUP": 129, "TERM": 143}


@pytest.mark.parametrize("signal", SIGNALS)
@pytest.mark.parametrize("moment", ["stop worker", "pg_dump"])
def test_an_interrupted_deploy_brings_the_running_release_back(server, signal, moment) -> None:
    _ok(server.deploy())
    first = server.release
    server.commit()
    result = server.deploy(FAKE_SIGNAL=f"{signal} {moment}")
    assert result.returncode == SIGNALS[signal]
    assert "CALLS ARE DOWN" in result.stderr and "was started again" in result.stderr
    time.sleep(3)  # longer than an abandoned stop takes
    for service in ("control-plane", "worker", "dashboard", "caddy"):
        assert (server.fake / "up" / service).read_text().strip() == first
    # A second Ctrl-C would reach every process in the script's own group.
    exposed = server.fake / "exposed"
    assert not exposed.exists() or "--wait-timeout" not in exposed.read_text()
    # The terminal may be gone.
    assert "was started again" in (server.backups / "last-failure.log").read_text()


@pytest.mark.parametrize("signal", SIGNALS)
@pytest.mark.parametrize(
    "command, moment, says, advice",
    [
        (("deploy.sh",), "build control-plane", "before anything changed", ""),
        (("deploy.sh",), "run --rm -T migrate$", "CALLS ARE DOWN", "deploy/rollback.sh"),
        (("deploy.sh",), "180 worker", "CALLS ARE DOWN", "deploy/rollback.sh"),
        (("deploy.sh", "start"), "180 worker", "CALLS MAY BE DOWN", "deploy/deploy.sh start"),
        (("rollback.sh",), "stop worker", "CALLS ARE DOWN", "deploy/rollback.sh"),
        (("rollback.sh",), "180 worker", "CALLS ARE DOWN", "deploy/rollback.sh"),
        (("restore.sh", "replace", "DUMP"), "CREATE DATABASE", "nothing was stopped", ""),
        (("restore.sh", "replace", "DUMP"), "stop worker", "CALLS ARE DOWN", "deploy/deploy.sh start"),
    ],
    ids=lambda value: " ".join(value) if isinstance(value, tuple) else value[:14],
)
def test_an_interrupted_script_says_what_state_things_are_in(server, signal, command, moment, says, advice) -> None:
    _ok(server.deploy())
    server.commit()
    _ok(server.deploy())
    dump = server.backup("manual-20260101T000000Z.dump")
    result = server.run(
        *[str(dump) if part == "DUMP" else part for part in command],
        answers=f"{command[0].removesuffix('.sh')}\n" if command[0] != "restore.sh" else "replace\n",
        FAKE_SIGNAL=f"{signal} {moment}",
    )
    assert result.returncode == SIGNALS[signal]
    assert says in result.stderr and advice in result.stderr.splitlines()[-1]


@pytest.mark.parametrize("command", ["deploy.sh", "rollback.sh"])
def test_an_interrupt_never_stops_the_worker_twice(server, command) -> None:
    """A second SIGTERM makes livekit-agents quit at once, and cuts the running calls."""
    assert server.deploy().returncode == 0
    server.commit()
    assert server.deploy().returncode == 0
    server.forget_calls()
    answer = command.removesuffix(".sh") + "\n"
    result = server.run(command, answers=answer, FAKE_SIGNAL="INT stop worker")
    assert result.returncode == 130
    assert "lets running calls end" in result.stderr
    assert len([call for call in server.calls() if call.endswith(" stop worker")]) == 1
    # The advice comes when it is safe to follow: the stop is over.
    if command == "rollback.sh":
        assert not (server.fake / "up" / "worker").exists()


@pytest.mark.parametrize("command", ["deploy.sh", "rollback.sh"])
def test_a_stop_that_never_ends_is_not_waited_for_forever(server, command) -> None:
    for _ in range(2):
        _ok(server.deploy())
        server.commit()
    server.forget_calls()
    answer = command.removesuffix(".sh") + "\n"
    stuck = {"FAKE_STOP": "30", "VOXA_STOP_LIMIT": "2"}
    result = server.run(command, answers=answer, FAKE_SIGNAL="INT stop worker", **stuck)
    assert result.returncode == 130
    assert "Ctrl-C is ignored" in result.stderr and "Docker did not finish the stop" in result.stderr
    advice = "deploy/deploy.sh start" if command == "deploy.sh" else "deploy/rollback.sh"
    assert advice in result.stderr.splitlines()[-1]
    assert "started again" not in result.stderr
    assert not [call for call in server.calls() if "--wait-timeout" in call]
    # And the lock is free for the command it names.
    assert "is running" not in server.run("backup.sh").stderr


def test_a_stop_is_waited_for_even_if_its_process_was_not_noted_yet() -> None:
    """The signal may arrive between starting the stop and recording its PID."""
    shield = re.search(r"^shield\(\) \{.*?^\}", (ROOT / "deploy" / "lib.sh").read_text(), re.M | re.S)[0]
    script = f'set -euo pipefail\ntell() {{ echo waiting; }}\n{shield}\nSTOPPING=starting\n%sshield\necho "$SECONDS"'
    for job, waited in (("sleep 2 &\n", True), ("", False)):
        result = subprocess.run(["bash", "-c", script % job], capture_output=True, text=True, check=True)
        assert ("waiting" in result.stdout) is waited
        assert (int(result.stdout.split()[-1]) >= 1) is waited


def test_a_rollback_interrupted_in_its_restore_knows_whether_calls_are_down(server) -> None:
    _ok(server.deploy())
    server.commit()
    (server.fake / "next_revision").write_text("0014")
    _ok(server.deploy())
    for moment, says in (("CREATE DATABASE", "nothing was stopped"), ("stop worker", "CALLS ARE DOWN")):
        (server.fake / "signalled").unlink(missing_ok=True)
        result = server.run("rollback.sh", answers="rollback\nreplace\n", FAKE_SIGNAL=f"INT {moment}")
        assert result.returncode == 130 and says in result.stderr.splitlines()[-1]


def test_a_failed_restore_reports_even_without_postgres(server) -> None:
    _ok(server.deploy())
    dump = server.backup("manual-20260101T000000Z.dump")
    server.tool(
        "docker",
        FAKE_DOCKER.replace(
            '"stop "*PG*)', '*" stop control-plane dashboard") : > "$FAKE/pg_volume" ;;\n  "stop "*PG*)'
        ),
    )
    result = server.run("restore.sh", "replace", str(dump), answers="replace\n")
    assert result.returncode != 0
    assert "CALLS ARE DOWN" in result.stderr.splitlines()[-1]


def test_metadata_block_spares_dns_and_is_not_repeated(server) -> None:
    """On GCP the metadata address is also the DNS server: blocking it all would stop every call."""
    rules = server.root.parent / "rules"
    server.tool(
        "iptables",
        '#!/bin/bash\nshift; op="$1"; shift\n'
        f'if [ "$op" = -C ]; then grep -qxF -- "$*" "{rules}" 2>/dev/null; else echo "$*" >> "{rules}"; fi\n',
    )
    for _ in range(2):
        result = server.run("block_metadata.sh", "apply")
        _ok(result)
    assert rules.read_text().splitlines() == [
        f"DOCKER-USER -d 169.254.169.254 -p {protocol} ! --dport 53 -j REJECT" for protocol in ("tcp", "udp")
    ]


def test_a_release_without_tenancy_is_refused(server) -> None:
    server.git("rm", "-q", "scripts/claim_default_workspace.py")
    server.commit()
    result = server.deploy()
    assert result.returncode != 0 and "W0-T" in result.stderr
    assert server.calls() == []


# --------------------------------------------------------------------------- #
#  First upgrade
# --------------------------------------------------------------------------- #


def test_first_upgrade_steps_cannot_be_skipped(server) -> None:
    for step, needed in (("build", "snapshot"), ("rehearse", "build"), ("cutover", "build"), ("start", "cutover")):
        result = server.run("first_upgrade.sh", step, answers="cutover\n")
        assert result.returncode != 0 and f"'{needed}'" in result.stderr, step
    server.upgrade.mkdir()
    (server.upgrade / "built").write_text(server.release)
    assert "'rehearse'" in server.run("first_upgrade.sh", "cutover", answers="cutover\n").stderr
    assert server.calls() == []


@pytest.fixture
def upgraded(server) -> Server:
    """Right after a finished cutover: the new Postgres runs, a snapshot exists."""
    server.old_setup()
    result = server.run("first_upgrade.sh", "snapshot", server.release)
    _ok(result)
    for name in ("cutover.started", "cutover.done", "new-volume.used"):
        (server.upgrade / name).touch()
    for name in ("built", "rehearsed"):
        (server.upgrade / name).write_text(server.release)
    server.env_file.write_text(server.env_file.read_text() + f"VOXA_RELEASE={server.release}\n")
    (server.fake / "volumes" / NEW).touch()
    (server.fake / "pg_volume").write_text(NEW)
    server.forget_calls()
    return server


def _saved(server: Server) -> list[Path]:
    return list(server.upgrade.glob("after-upgrade-*.dump"))


def test_rollback_starts_a_stopped_postgres_to_save_its_data(upgraded) -> None:
    (upgraded.fake / "pg_volume").write_text("")
    result = upgraded.run("first_upgrade.sh", "rollback", answers="rollback\n")
    _ok(result)
    assert len(_saved(upgraded)) == 1
    assert (upgraded.fake / "pg_volume").read_text().strip() == OLD
    assert (upgraded.fake / "volumes" / NEW).exists()


def test_rollback_loses_data_only_when_told_to(upgraded) -> None:
    result = upgraded.run("first_upgrade.sh", "rollback", answers="rollback\n\n", FAKE_FAIL="pg_dump")
    assert result.returncode != 0 and 'Type "lose"' in result.stdout
    assert (upgraded.fake / "pg_volume").read_text() == NEW, "the service was stopped"
    result = upgraded.run("first_upgrade.sh", "rollback", answers="rollback\nlose\n", FAKE_FAIL="pg_dump")
    _ok(result)

    # The volume is now the only copy, so the next cutover does not offer to delete it.
    (upgraded.upgrade / "rehearsed").write_text(upgraded.release)
    result = upgraded.run("first_upgrade.sh", "cutover", answers="cutover\ndiscard\n")
    assert result.returncode != 0 and "no readable dump" in result.stderr
    assert (upgraded.fake / "volumes" / NEW).exists()


@pytest.mark.parametrize("dump", ["kept", "deleted", "damaged"])
def test_the_new_volume_is_discarded_only_with_a_readable_dump(upgraded, dump) -> None:
    _ok(upgraded.run("first_upgrade.sh", "rollback", answers="rollback\n"))
    (file,) = _saved(upgraded)
    if dump == "deleted":
        file.unlink()
    elif dump == "damaged":
        file.write_text("cut off")
    (upgraded.upgrade / "rehearsed").write_text(upgraded.release)
    result = upgraded.run("first_upgrade.sh", "cutover", answers="cutover\ndiscard\n")
    assert ('Type "discard"' in result.stdout) is (dump == "kept")
    assert bool([c for c in upgraded.calls() if f"volume rm {NEW}" in c]) is (dump == "kept")


def test_a_repeated_rollback_does_not_mistake_the_old_database_for_the_new(upgraded) -> None:
    result = upgraded.run("first_upgrade.sh", "rollback", answers="rollback\n", FAKE_FAIL="upgrade/old.* up ")
    assert result.returncode != 0
    (upgraded.fake / "pg_volume").write_text(OLD)
    _ok(upgraded.run("first_upgrade.sh", "rollback", answers="rollback\n"))
    assert len(_saved(upgraded)) == 1


@pytest.mark.parametrize("signal", SIGNALS)
def test_use_after_an_interrupted_rollback_is_saved_by_the_next_one(upgraded, signal) -> None:
    result = upgraded.run("first_upgrade.sh", "rollback", answers="rollback\n", FAKE_SIGNAL=f"{signal} ^stop .*PG")
    assert result.returncode == SIGNALS[signal]
    assert "CALLS ARE DOWN" in result.stderr and len(_saved(upgraded)) == 1
    result = upgraded.run("first_upgrade.sh", "start")
    _ok(result)
    assert not (upgraded.upgrade / "rollback.dump").exists()
    time.sleep(1.1)  # dumps are named to the second
    later = "a complete dump, with what was written since"
    result = upgraded.run("first_upgrade.sh", "rollback", answers="rollback\n", FAKE_DUMP=later)
    _ok(result)
    assert Path((upgraded.upgrade / "rollback.dump").read_text().strip()).read_text() == later


def test_rollback_saves_the_data_after_the_last_write(upgraded) -> None:
    _ok(upgraded.run("first_upgrade.sh", "start"))
    upgraded.forget_calls()
    _ok(upgraded.run("first_upgrade.sh", "rollback", answers="rollback\n"))
    calls = upgraded.calls()
    dumped = next(i for i, call in enumerate(calls) if "pg_dump" in call)
    stopped = [i for i, call in enumerate(calls) if "] stop " in call]
    assert len(stopped) == 6 and stopped[4] < dumped < stopped[5] and "PG" in calls[stopped[5]]


@pytest.mark.parametrize("signal", SIGNALS)
@pytest.mark.parametrize(
    "step, moment, advice",
    [("cutover", "pg_dump", "rollback"), ("start", "180 worker", "rollback"), ("rollback", "pg_dump", "start")],
)
def test_an_interrupted_upgrade_step_says_calls_are_down(upgraded, signal, step, moment, advice) -> None:
    if step == "cutover":
        _ok(upgraded.run("first_upgrade.sh", "rollback", answers="rollback\n"))
        (upgraded.upgrade / "rehearsed").write_text(upgraded.release)
    result = upgraded.run("first_upgrade.sh", step, answers=f"{step}\ndiscard\n", FAKE_SIGNAL=f"{signal} {moment}")
    assert result.returncode == SIGNALS[signal]
    assert "CALLS " in result.stderr and f"first_upgrade.sh {advice}" in result.stderr.splitlines()[-1]


def test_snapshot_refuses_on_an_upgraded_server(server) -> None:
    """Its state directory may be long gone, and a new one would block every routine script."""
    result = server.run("first_upgrade.sh", "snapshot", server.release)
    assert result.returncode != 0 and "already runs the new setup" in result.stderr
    assert not server.upgrade.exists()


def test_rollback_before_the_cutover_changes_nothing(server) -> None:
    server.old_setup()
    _ok(server.run("first_upgrade.sh", "snapshot", server.release))
    server.forget_calls()
    result = server.run("first_upgrade.sh", "rollback")
    assert result.returncode == 0 and "Keep" in result.stdout and "delete" not in result.stdout
    assert server.calls() == []


def test_a_failed_snapshot_can_be_retried(server) -> None:
    server.old_setup()
    assert server.run("first_upgrade.sh", "snapshot", server.release, FAKE_FAIL="pg_dump").returncode != 0
    result = server.run("first_upgrade.sh", "snapshot", server.release)
    _ok(result)
    # And after someone moved or deleted the directory by hand.
    shutil.rmtree(server.upgrade)
    result = server.run("first_upgrade.sh", "snapshot", server.release)
    _ok(result)


def test_start_tells_a_failed_check_from_a_service_that_is_down(upgraded) -> None:
    result = upgraded.run("first_upgrade.sh", "start", FAIL_SMOKE="1")
    assert "All services are running" in result.stderr
    result = upgraded.run("first_upgrade.sh", "start", FAKE_FAIL="180 worker")
    assert "CALLS MAY BE DOWN" in result.stderr


# --------------------------------------------------------------------------- #
#  Around the scripts
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("arrives", [True, False], ids=["in time", "never"])
def test_smoke_waits_for_the_first_certificate(server, arrives) -> None:
    server.tool("sleep", f'#!/bin/bash\necho "$1" >> "{server.fake}/slept"\n')
    ready = 3 if arrives else 999
    server.tool(
        "curl",
        f'#!/bin/bash\n[ "$(wc -l < "{server.fake}/slept" 2>/dev/null || echo 0)" -ge {ready} ] '
        "&& echo -n 200 || { echo -n 000; exit 35; }\n",
    )
    result = server.run("smoke.sh")
    slept = [int(line) for line in (server.fake / "slept").read_text().split()]
    assert ("ok:   health" in result.stdout) is arrives
    assert sum(slept) == (15 if arrives else 120)


def test_the_nightly_backup_may_wait_for_the_lock_and_still_finish() -> None:
    unit = (ROOT / "deploy" / "systemd" / "voxa-backup.service").read_text()
    hours = int(re.search(r"^TimeoutStartSec=(\d+)h$", unit, re.M)[1])
    wait = int(re.search(r"flock -w (\d+)", (ROOT / "deploy" / "lib.sh").read_text())[1])
    assert hours * 3600 >= wait + 3600


def test_systemd_runs_installed_copies() -> None:
    """Units must survive a checkout without deploy/, and root must not run a user's file."""
    units = list((ROOT / "deploy" / "systemd").glob("*.service"))
    assert len(units) == 2
    for unit in units:
        (command,) = [x for x in unit.read_text().splitlines() if x.startswith("ExecStart=")]
        assert command.startswith("ExecStart=/usr/local/"), unit


def test_the_installed_backup_works_without_a_deploy_directory(server) -> None:
    installed = server.root.parent / "installed"
    (server.root / "deploy").rename(installed)
    result = subprocess.run(
        ["bash", str(installed / "backup.sh"), "daily"],
        env={**server.env, "VOXA_ROOT": str(server.root)},
        capture_output=True,
        text=True,
        check=False,
    )
    _ok(result)
    assert len(list(server.backups.glob("daily-*.dump"))) == 1
