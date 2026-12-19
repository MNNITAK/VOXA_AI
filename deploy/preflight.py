#!/usr/bin/env python3
"""Check the server's .env and the resolved compose files before a deploy.

    python3 deploy/preflight.py [--first]

Standard library only: it runs on the host. Prints names and problems, never a
secret's value. ``--first`` adds what only the first deploy needs.
"""

from __future__ import annotations

import json
import re
import shutil
import socket
import stat
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

REQUIRED = {
    "DOMAIN": "the site's host name, e.g. app.example.in",
    "ACME_EMAIL": "Let's Encrypt writes here when a certificate cannot be renewed",
    "MASTER_KEY": "copy it unchanged from the old .env, or every stored provider key is lost",
    "POSTGRES_PASSWORD": "new value",
    "DATABASE_URL": "postgresql+asyncpg://voxa_app:<password>@postgres:5432/voiceos",
    "MIGRATE_DATABASE_URL": "postgresql+asyncpg://voxa_owner:<password>@postgres:5432/voiceos",
    "SERVICE_TOKEN": "new value",
    "PROXY_SECRET": "new value",
    "AUTH_ISSUER": "Clerk's Frontend API URL, https://...",
    "NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY": "pk_...",
    "CLERK_SECRET_KEY": "sk_...",
    "LIVEKIT_URL": "wss://...",
    "LIVEKIT_API_KEY": "from LiveKit Cloud",
    "LIVEKIT_API_SECRET": "from LiveKit Cloud",
}
GENERATE = 'python3 -c "import secrets; print(secrets.token_urlsafe(32))"'
HOST = re.compile(r"(?=.{4,253}$)([a-z0-9]([a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}")
#: Written into SQL and URLs by the deploy scripts, so kept to safe characters.
PASSWORD = re.compile(r"[A-Za-z0-9_-]{16,}")


def read_env(text: str) -> dict[str, str]:
    values = {}
    for line in text.splitlines():
        if match := re.fullmatch(r"\s*([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*", line):
            value = match[2]
            if len(value) > 1 and value[0] == value[-1] and value[0] in "'\"":
                value = value[1:-1]
            values[match[1]] = value
    return values


def env_problems(env: dict[str, str], *, first: bool = False) -> list[str]:
    problems = [f"{name} is missing ({hint})" for name, hint in REQUIRED.items() if not env.get(name)]

    def bad(name: str, pattern: re.Pattern[str] | str, message: str) -> None:
        if env.get(name) and not re.fullmatch(pattern, env[name]):
            problems.append(f"{name} {message}")

    if env.get("DOMAIN") != "localhost":
        bad("DOMAIN", HOST, "must be a bare lower-case host name: no https://, port or path")
        bad("LIVEKIT_URL", r"wss://\S+", "must start with wss://")
    bad("ACME_EMAIL", r"[^@\s]+@[^@\s]+\.[^@\s]+", "is not an email address")
    bad("POSTGRES_PASSWORD", PASSWORD, f"must be 16+ letters, digits, - or _: {GENERATE}")
    for name, role in (("DATABASE_URL", "voxa_app"), ("MIGRATE_DATABASE_URL", "voxa_owner")):
        bad(
            name,
            rf"postgresql\+asyncpg://{role}:{PASSWORD.pattern}@postgres:5432/voiceos",
            f"must look like {REQUIRED[name]}, with a password of 16+ letters, digits, - or _",
        )
    for name in ("SERVICE_TOKEN", "PROXY_SECRET", "ADMIN_API_KEY"):
        bad(name, r".{32,}", f"must be 32+ characters: {GENERATE}")
    bad("AUTH_ISSUER", r"https://\S+", "must start with https://")
    bad("NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY", r"pk_(live|test)_\S+", "must start with pk_")
    bad("CLERK_SECRET_KEY", r"sk_(live|test)_\S+", "must start with sk_")

    secrets = ("SERVICE_TOKEN", "PROXY_SECRET", "ADMIN_API_KEY", "POSTGRES_PASSWORD", "MASTER_KEY")
    used = [env[name] for name in secrets if env.get(name)]
    if len(used) != len(set(used)):
        problems.append(f"{', '.join(secrets)} must all be different")
    if env.get("API_KEY"):
        problems.append("API_KEY must be deleted: browsers were given it. Do not reuse its value")
    if env.get("COMPOSE_FILE") != "docker-compose.yml:docker-compose.prod.yml":
        problems.append("COMPOSE_FILE=docker-compose.yml:docker-compose.prod.yml is missing")
    if first and not env.get("SHARED_DID"):
        problems.append("SHARED_DID is missing (the shared number exactly as stored, e.g. +9180...)")
    return problems


def compose_problems(config: dict) -> list[str]:
    """Nothing but Caddy may publish a port, whatever the files look like."""
    problems = []
    for name, service in config["services"].items():
        for port in service.get("ports", []):
            if name != "caddy" or port.get("published") not in ("80", "443"):
                problems.append(f"service {name} publishes port {port.get('published')}")
    for name in ("control-plane", "worker", "migrate"):
        service = config["services"].get(name)
        if service and service["environment"].get("ENVIRONMENT") != "production":
            problems.append(f"service {name} does not run with ENVIRONMENT=production")
    return problems


def resolved_problems() -> list[str]:
    files = ["-f", "docker-compose.yml", "-f", "docker-compose.prod.yml"]
    result = subprocess.run(
        ["docker", "compose", *files, "--profile", "*", "config", "--format", "json"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode:
        return [f"docker compose cannot read the configuration: {result.stderr.strip()}"]
    return compose_problems(json.loads(result.stdout))


def host_problems(domain: str) -> list[str]:
    problems = []
    mode = stat.S_IMODE((ROOT / ".env").stat().st_mode)
    if mode & 0o077:
        problems.append(".env can be read by other users: chmod 600 .env")
    if (ROOT / "docker-compose.override.yml").exists():
        problems.append("docker-compose.override.yml is replaced by docker-compose.prod.yml: move it away")
    if shutil.disk_usage(ROOT).free < 8 * 1024**3:
        problems.append("less than 8 GB of disk is free; images and backups need it")
    if domain and domain != "localhost":
        try:
            found = {info[4][0] for info in socket.getaddrinfo(domain, 443, type=socket.SOCK_STREAM)}
        except OSError:
            problems.append(f"{domain} does not resolve: create its DNS A record")
        else:
            if any(":" in address for address in found):
                problems.append(f"{domain} has an AAAA record; only IPv4 is served, so delete it")
            print(f"{domain} resolves to {', '.join(sorted(found))} - this must be this server")
    return problems


def main() -> int:
    if not (ROOT / ".env").exists():
        print("ERROR: there is no .env; see docs/DEPLOY.md", file=sys.stderr)
        return 1
    env = read_env((ROOT / ".env").read_text())
    problems = env_problems(env, first="--first" in sys.argv[1:])
    # Compose would only repeat what is missing, at length.
    problems += host_problems(env.get("DOMAIN", "")) + ([] if problems else resolved_problems())
    for problem in problems:
        print(f"ERROR: {problem}", file=sys.stderr)
    if env.get("NEXT_PUBLIC_CLERK_PUBLISHABLE_KEY", "").startswith("pk_test_"):
        print("warning: Clerk development keys (pk_test_): fine for a trial, not for real users")
    if not problems:
        print("preflight: ok")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
