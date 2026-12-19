"""docker-compose.yml as Compose resolves it (ARCHITECTURE §16.1).

Resolved in a temporary directory with a copy of ``.env.example``, so neither a
developer's ``.env`` nor an untracked override file can influence the result.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from core.config.settings import Settings

ROOT = Path(__file__).resolve().parents[1]
APP_SERVICES = ("control-plane", "scheduler", "worker", "migrate")
OWNER_URL = "postgresql+asyncpg://voxa_owner:owner-test-only@postgres:5432/voiceos"


def _compose_available() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "compose", "version"], capture_output=True, check=False).returncode == 0


# CI must not pass by skipping.
pytestmark = pytest.mark.skipif(
    not os.environ.get("CI") and not _compose_available(), reason="docker compose is not installed"
)


@pytest.fixture
def project(tmp_path: Path) -> Path:
    shutil.copy(ROOT / "docker-compose.yml", tmp_path)
    env = (ROOT / ".env.example").read_text()
    assert "\nMIGRATE_DATABASE_URL=\n" in env
    (tmp_path / ".env").write_text(
        env.replace("\nMIGRATE_DATABASE_URL=\n", f"\nMIGRATE_DATABASE_URL={OWNER_URL}\n")
    )
    return tmp_path


def _services(project: Path, *profiles: str) -> dict:
    # A clean environment: conftest exports DATABASE_URL, which Compose would interpolate.
    env = {k: os.environ[k] for k in ("PATH", "HOME", "DOCKER_CONFIG") if k in os.environ}
    flags = [flag for profile in profiles for flag in ("--profile", profile)]
    result = subprocess.run(
        ["docker", "compose", *flags, "config", "--format", "json"],
        cwd=project,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)["services"]


def test_service_names_are_stable(project: Path) -> None:
    """The live server's untracked override file refers to these names."""
    names = {"postgres", "control-plane", "scheduler", "worker", "dashboard"}
    assert set(_services(project)) == names
    assert set(_services(project, "migrate")) == {*_services(project), "migrate"}


def test_python_services_share_one_image(project: Path) -> None:
    """Building any of them refreshes ``migrate``, which a plain build skips."""
    services = _services(project, "migrate")
    assert len({services[name]["image"] for name in APP_SERVICES}) == 1
    assert len({json.dumps(services[name]["build"], sort_keys=True) for name in APP_SERVICES}) == 1
    others = {service.get("image") for name, service in services.items() if name not in APP_SERVICES}
    assert services["migrate"]["image"] not in others


def test_only_migrate_receives_the_owner_credentials(project: Path) -> None:
    services = _services(project, "migrate")
    assert services["migrate"]["environment"]["MIGRATE_DATABASE_URL"] == OWNER_URL
    for name in ("control-plane", "scheduler", "worker"):
        assert services[name]["environment"]["MIGRATE_DATABASE_URL"] == ""
    for name, service in services.items():
        if name != "migrate":
            assert "voxa_owner" not in json.dumps(service), name


def test_undelivered_reports_outlive_the_worker_container(project: Path) -> None:
    worker = _services(project)["worker"]
    mounts = {m["target"]: m["source"] for m in worker["volumes"] if m["type"] == "volume"}
    # /app is the repository in the image.
    default = Path("/app") / Settings.model_fields["worker_spool_dir"].default.relative_to(ROOT)
    assert "WORKER_SPOOL_DIR" not in worker["environment"]
    assert mounts[str(default)].endswith("worker-spool")


def test_a_redeploy_waits_for_the_longest_call(project: Path) -> None:
    """Docker kills after 10 s by default, with the caller on the line."""
    grace = re.fullmatch(r"(\d+)m0s", _services(project)["worker"]["stop_grace_period"])
    assert int(grace[1]) * 60 > Settings.model_fields["max_call_seconds"].default


def test_the_loops_run_in_the_scheduler_and_only_there(project: Path) -> None:
    from control_plane.scheduler import __main__ as process

    services = _services(project)
    scheduler = services["scheduler"]
    assert scheduler["command"] == ["python", "-m", "control_plane.scheduler"]
    assert services["control-plane"]["environment"]["BACKGROUND_LOOPS"] == "false"
    assert str(process.ALIVE_FILE) in scheduler["healthcheck"]["test"][-1]
    assert scheduler["stop_grace_period"] == "1m0s" and process.SHUTDOWN_S < 60


def test_an_override_may_put_postgres_behind_a_profile(project: Path) -> None:
    """The live override does; a hard dependency makes every compose command fail."""
    (project / "docker-compose.override.yml").write_text(
        """
services:
  postgres:
    profiles: [postgres]
  control-plane:
    ports: !override ["127.0.0.1:8000:8000"]
  worker:
    profiles: [worker]
  dashboard:
    profiles: [dashboard]
"""
    )
    services = _services(project, "migrate")
    assert set(services) == {"control-plane", "scheduler", "migrate"}
    assert [port["host_ip"] for port in services["control-plane"]["ports"]] == ["127.0.0.1"]
    assert "postgres" in _services(project, "postgres")


def test_blank_owner_url_falls_back_to_the_runtime_url(monkeypatch) -> None:
    """What the blanked services see: no owner URL, not an empty-string URL."""
    from core.config.settings import Settings

    monkeypatch.setenv("MIGRATE_DATABASE_URL", "")
    settings = Settings()
    assert (settings.migrate_database_url or settings.database_url) == settings.database_url
