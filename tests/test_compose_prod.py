"""The production stack as Compose resolves it (ARCHITECTURE §9.1, §16.1)."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from core.config.settings import Settings
from tests.test_compose import ROOT, pytestmark  # noqa: F401 - same skip rule

GIB = 1024**3
#: Everything docs/DEPLOY.md asks for; none of it is real.
SECRETS = {
    "MASTER_KEY": "master-key-test-only",
    "POSTGRES_PASSWORD": "superuser-test-only",
    "DATABASE_URL": "postgresql+asyncpg://voxa_app:app-role-test-only@postgres:5432/voiceos",
    "MIGRATE_DATABASE_URL": "postgresql+asyncpg://voxa_owner:owner-role-test-only@postgres:5432/voiceos",
    "SERVICE_TOKEN": "service-token-test-only-000000000000",
    "PROXY_SECRET": "proxy-secret-test-only-0000000000000",
    "ADMIN_API_KEY": "admin-key-test-only-0000000000000000",
    "CLERK_SECRET_KEY": "sk_test_only",
}
REQUIRED = {
    **SECRETS,
    "DOMAIN": "app.example.com",
    "ACME_EMAIL": "ops@example.com",
    "NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY": "pk_test_only",
    "AUTH_ISSUER": "https://clerk.example.com",
}


def _config(directory: Path, values: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Resolve both files next to a .env.example whose values are filled in."""
    for name in ("docker-compose.yml", "docker-compose.prod.yml"):
        shutil.copy(ROOT / name, directory)
    text = (ROOT / ".env.example").read_text()
    for name, value in values.items():
        text = re.sub(rf"^#? ?{name}=.*$", "", text, flags=re.M) + f"\n{name}={value}\n"
    (directory / ".env").write_text(text)
    env = {k: os.environ[k] for k in ("PATH", "HOME", "DOCKER_CONFIG") if k in os.environ}
    env["DOCKER_HOST"] = "unix:///nonexistent"  # `config` needs no daemon
    files = ["-f", "docker-compose.yml", "-f", "docker-compose.prod.yml"]
    return subprocess.run(
        ["docker", "compose", *files, "--profile", "*", "config", "--format", "json"],
        cwd=directory,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.fixture(scope="module")
def stack(tmp_path_factory) -> dict:
    result = _config(tmp_path_factory.mktemp("prod"), REQUIRED)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.fixture(scope="module")
def services(stack) -> dict:
    return stack["services"]


def test_only_caddy_publishes_ports(services) -> None:
    published = {
        (name, port["host_ip"], port["published"], port["protocol"])
        for name, service in services.items()
        for port in service.get("ports", [])
    }
    assert published == {("caddy", "0.0.0.0", "80", "tcp"), ("caddy", "0.0.0.0", "443", "tcp")}
    assert not any(service.get("network_mode") == "host" for service in services.values())


def test_the_development_file_publishes_on_loopback_only() -> None:
    """The base file is what runs if someone forgets the production one."""
    text = (ROOT / "docker-compose.yml").read_text()
    published = re.findall(r'^\s*- "(\S+:\d+)"$', text, flags=re.M)
    assert len(published) == 3 and all(port.startswith("127.0.0.1:") for port in published)


def test_a_copied_env_example_cannot_open_the_api(services) -> None:
    """.env.example says ENVIRONMENT=development and AUTH_PROVIDER=none."""
    example = (ROOT / ".env.example").read_text()
    assert "\nENVIRONMENT=development\n" in example and "\nAUTH_PROVIDER=none\n" in example
    for name in ("control-plane", "scheduler", "worker", "migrate"):
        assert services[name]["environment"]["ENVIRONMENT"] == "production"
    env = services["control-plane"]["environment"]
    settings = Settings(**{k.lower(): v for k, v in env.items() if k.lower() in Settings.model_fields})
    assert settings.is_production and not settings.open_access
    assert settings.access_problems() == []
    assert settings.authorized_party_list == ["https://app.example.com"]


@pytest.mark.parametrize(
    "name",
    ["DOMAIN", "ACME_EMAIL", "POSTGRES_PASSWORD", "DATABASE_URL", "MIGRATE_DATABASE_URL", "PROXY_SECRET"]
    + ["CLERK_SECRET_KEY", "NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY"],
)
def test_a_missing_setting_is_named(tmp_path, name) -> None:
    result = _config(tmp_path, {**REQUIRED, name: ""})
    assert result.returncode != 0
    assert f"set {name}" in result.stderr


def test_only_caddys_fixed_address_is_trusted(stack, services) -> None:
    address = services["caddy"]["networks"]["edge"]["ipv4_address"]
    assert services["control-plane"]["environment"]["TRUSTED_PROXIES"] == address
    pool = stack["networks"]["edge"]["ipam"]["config"][0]
    assert ipaddress.ip_address(address) in ipaddress.ip_network(pool["subnet"])
    # Or Docker could hand it to another container while Caddy is down.
    assert ipaddress.ip_address(address) not in ipaddress.ip_network(pool["ip_range"])
    assert {"caddy", "dashboard", "control-plane"} == {
        name for name, service in services.items() if "edge" in service["networks"]
    }


def test_postgres_is_reachable_only_by_what_needs_it(stack, services) -> None:
    assert set(services["postgres"]["networks"]) == {"db"}
    assert stack["networks"]["db"]["internal"] is True
    members = {name for name, service in services.items() if "db" in service["networks"]}
    assert members == {"postgres", "control-plane", "scheduler", "migrate"}


def test_secrets_reach_only_the_services_that_use_them(services) -> None:
    holders = {
        name: {
            service
            for service, spec in services.items()
            if value in json.dumps([spec.get("environment"), spec.get("build"), spec.get("command")])
        }
        for name, value in SECRETS.items()
    }
    assert holders["MIGRATE_DATABASE_URL"] == {"migrate"}
    assert holders["CLERK_SECRET_KEY"] <= {"dashboard", "migrate"}
    assert holders["PROXY_SECRET"] <= {"dashboard", "control-plane", "migrate"}
    assert holders["MASTER_KEY"] <= {"control-plane", "scheduler", "migrate"}
    assert holders["SERVICE_TOKEN"] <= {"control-plane", "worker", "migrate"}
    assert holders["POSTGRES_PASSWORD"] <= {"postgres", "migrate"}
    # The worker has no database access (§16.1).
    assert "postgres:5432" not in json.dumps(services["worker"]["environment"])
    assert not any("sk_test_only" in json.dumps(s.get("build")) for s in services.values())


def test_limits_protect_the_worker(services) -> None:
    shares = {name: service["cpu_shares"] for name, service in services.items()}
    others = {name: value for name, value in shares.items() if name != "worker"}
    assert shares["worker"] == 2048 and max(others.values()) <= shares["worker"] / 2
    # Uncapped, it may use every idle core; nothing else can take a whole VM.
    assert "cpus" not in services["worker"]
    assert all(0 < services[name]["cpus"] <= 1 for name in others)
    assert services["worker"]["oom_score_adj"] < 0
    assert services["postgres"]["oom_score_adj"] < 0
    # A stop during a call must outlast the longest call (MAX_CALL_SECONDS).
    grace = re.fullmatch(r"(\d+)m0s", services["worker"]["stop_grace_period"])
    assert int(grace[1]) * 60 > Settings.model_fields["max_call_seconds"].default

    memory = {name: int(service["mem_limit"]) for name, service in services.items()}
    always_on = sum(size for name, size in memory.items() if name != "migrate")
    assert always_on <= 7 * GIB
    assert memory["worker"] == max(memory.values())


def test_the_first_deployments_volume_is_left_alone(services) -> None:
    """It is the rollback, and its files may come from another C library."""
    for name, service in services.items():
        sources = {volume["source"] for volume in service.get("volumes", [])}
        assert "voiceos-pgdata" not in sources, name
    (volume,) = services["worker"]["volumes"]
    assert volume["source"] == "worker-spool"
    # Undelivered call reports must land on it: nothing else outlives a deploy.
    spool = Path("/app") / Settings.model_fields["worker_spool_dir"].default.relative_to(ROOT)
    assert "WORKER_SPOOL_DIR" not in services["worker"]["environment"]
    assert spool.is_relative_to(volume["target"])


def test_images_are_pinned_or_tagged_by_release(services) -> None:
    for name in ("control-plane", "scheduler", "worker", "migrate", "embedder"):
        assert services[name]["image"] == "voxa-ai-app:unreleased"
    for name in ("caddy", "postgres"):
        assert re.search(r":\d+\.\d+\.\d+-", services[name]["image"]), name


def test_postgres_is_healthy_only_once_it_listens_on_tcp(services) -> None:
    """The temporary server that sets up a new volume answers on the socket."""
    assert "-h 127.0.0.1" in services["postgres"]["healthcheck"]["test"][-1]


def test_the_embedder_is_optional_and_keeps_its_model(services) -> None:
    assert services["embedder"]["profiles"] == ["embedder"]
    (volume,) = services["embedder"]["volumes"]
    assert (volume["source"], volume["target"]) == ("embedder-model", "/models")
