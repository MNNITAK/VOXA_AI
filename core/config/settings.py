"""Process-level settings loaded from the environment.

Only *infrastructure* settings live here - database URL, master encryption key,
media transport credentials. Provider API keys deliberately do **not**: those
are managed in the dashboard and stored encrypted (see
``control_plane/services/credentials.py``). Environment variables are accepted
as a bootstrap fallback so an existing ``.env`` keeps working, but the vault is
the source of truth.
"""

from __future__ import annotations

import functools
import logging
from pathlib import Path

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logger = logging.getLogger(__name__)

REPO_ROOT = Path(__file__).resolve().parents[2]

#: Local development database (docker compose ``postgres`` service).
DEFAULT_DATABASE_URL = "postgresql+asyncpg://voxa:voxa@127.0.0.1:5432/voxa"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=(REPO_ROOT / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # -- app ---------------------------------------------------------------
    environment: str = "development"
    log_level: str = "INFO"
    #: Emit logs as JSON lines. Recommended in production for log shipping.
    log_json: bool = False

    # -- control plane -----------------------------------------------------
    #: Runtime role (``voxa_app``): no DDL. Postgres 16 + pgvector only (A5).
    database_url: str = Field(default=DEFAULT_DATABASE_URL)
    #: Owner role (``voxa_owner``) used by the ``migrate`` service and by
    #: development boots that run ``alembic upgrade head``. Falls back to
    #: :attr:`database_url` when unset.
    migrate_database_url: str | None = None
    #: Open a fresh connection per use instead of pooling. The test suite sets
    #: it because each test runs on its own event loop and asyncpg connections
    #: cannot cross loops.
    db_null_pool: bool = False
    api_host: str = "0.0.0.0"
    api_port: int = 8000
    #: Comma-separated origins allowed to call the API.
    #:
    #: Deliberately a plain string rather than ``list[str]``: pydantic-settings
    #: JSON-decodes complex types at the *source* level, before any validator
    #: runs, so a natural ``CORS_ORIGINS=http://localhost:3000`` in .env raises
    #: a JSONDecodeError. Parsing happens in :attr:`cors_origin_list` instead.
    #: (``NoDecode`` would be the tidier fix but is not in pydantic-settings
    #: 2.6, which is what most environments still resolve to.)
    cors_origins: str = "http://localhost:3000"
    #: Shared secret for dashboard → API calls. Generated on first run if unset.
    api_key: str | None = None
    #: Shared secret for worker → control-plane calls. Separate from
    #: :attr:`api_key` so the worker's credential is not also a tenant's: the
    #: worker reports call progress for every workspace and must never be
    #: presentable as a customer. Falls back to ``api_key`` while unset, which is
    #: what the worker sends today.
    service_token: str | None = None

    # -- crypto ------------------------------------------------------------
    #: Fernet key encrypting the credential vault. MUST be set and backed up in
    #: production - losing it means losing every stored provider credential.
    master_key: str | None = None

    # -- identity ----------------------------------------------------------
    #: Which identity backend verifies dashboard sign-ins.
    #:
    #: ``none``  - no user identity; the workspace API key is the only principal.
    #:             This is the self-hosted default and what every existing
    #:             install keeps doing.
    #: ``stub``  - development only. Accepts unsigned tokens so the tenancy work
    #:             is testable before an identity provider exists. Refuses to
    #:             load when ENVIRONMENT is production.
    #: ``clerk`` - verifies Clerk-issued JWTs against the published JWKS.
    auth_provider: str = "none"
    #: Token issuer, e.g. ``https://your-app.clerk.accounts.dev``. JWKS is
    #: discovered from it when ``auth_jwks_url`` is not given explicitly.
    auth_issuer: str | None = None
    auth_jwks_url: str | None = None
    #: Expected ``aud`` claim. Left unset, the audience check is skipped - which
    #: is correct for Clerk session tokens, as they do not carry one by default.
    auth_audience: str | None = None
    #: Give a first-time sign-in its own empty workspace instead of refusing it.
    #:
    #: Off by default because a self-hosted install has a fixed set of
    #: workspaces an operator creates deliberately, and silently minting more on
    #: every unrecognised token would be surprising there. A public signup funnel
    #: needs the opposite, so it opts in.
    #:
    #: This does not weaken tenant isolation: the workspace created is new and
    #: empty, never an existing one. The rule it must never break - that a
    #: caller is never handed a workspace holding someone else's data - is
    #: untouched.
    auto_provision_workspace: bool = False

    # -- media transport (LiveKit) ----------------------------------------
    livekit_url: str | None = None
    livekit_api_key: str | None = None
    livekit_api_secret: str | None = None

    # -- telephony ---------------------------------------------------------
    sip_trunk_id: str | None = None
    sip_domain: str | None = None
    outbound_caller_id: str | None = None
    default_transfer_number: str | None = None

    # -- storage -----------------------------------------------------------
    recordings_dir: Path = REPO_ROOT / "data" / "recordings"

    # -- engine tuning -----------------------------------------------------
    #: Concurrent live calls a single worker will accept.
    max_concurrent_calls: int = 25
    #: Retain raw per-frame audio metrics. Verbose; useful when tuning barge-in.
    debug_audio_metrics: bool = False

    @field_validator("log_level")
    @classmethod
    def _upper(cls, v: str) -> str:
        return v.upper()

    @field_validator("database_url", mode="before")
    @classmethod
    def _default_database_url(cls, v: object) -> object:
        """Treat a blank ``DATABASE_URL=`` as unset.

        A commented-out key in .env falls back to the Python default, but a key
        present with an empty value does not - pydantic-settings sees ``""`` as
        a real value and hands SQLAlchemy an unparseable URL. Since .env.example
        ships the key blank so operators can see it exists, blank has to mean
        "use the default".
        """
        if v is None or (isinstance(v, str) and not v.strip()):
            return DEFAULT_DATABASE_URL
        return v

    @field_validator(
        "master_key",
        "api_key",
        "livekit_url",
        "livekit_api_key",
        "livekit_api_secret",
        "sip_trunk_id",
        "sip_domain",
        "outbound_caller_id",
        "default_transfer_number",
        "auth_issuer",
        "auth_jwks_url",
        "auth_audience",
        "service_token",
        "migrate_database_url",
        mode="before",
    )
    @classmethod
    def _blank_is_unset(cls, v: object) -> object:
        """Same reasoning for optional strings: blank means not configured."""
        if isinstance(v, str) and not v.strip():
            return None
        return v

    # -- derived -----------------------------------------------------------

    @property
    def cors_origin_list(self) -> list[str]:
        """Allowed origins, parsed. Accepts a comma-separated list or ``*``."""
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def is_production(self) -> bool:
        return self.environment.lower() in {"production", "prod"}

    @property
    def livekit_configured(self) -> bool:
        return bool(self.livekit_url and self.livekit_api_key and self.livekit_api_secret)

    @property
    def auth_mode(self) -> str:
        """Normalised :attr:`auth_provider`, with the unsafe combination refused.

        A stub that accepts unsigned tokens is a total authentication bypass, so
        it degrades to ``none`` in production rather than being trusted. Failing
        closed here means a bad deploy loses dashboard sign-in - loud and
        obvious - instead of silently accepting forged identities.
        """
        mode = (self.auth_provider or "none").strip().lower()
        if mode not in {"none", "stub", "clerk"}:
            logger.error("unknown AUTH_PROVIDER %r - falling back to 'none'", mode)
            return "none"
        if mode == "stub" and self.is_production:
            logger.error(
                "AUTH_PROVIDER=stub is refused in production (it accepts unsigned "
                "tokens). Falling back to 'none'."
            )
            return "none"
        return mode

    def validate_for_runtime(self) -> list[str]:
        """Return human-readable problems that would break a live call.

        Called on API startup and surfaced in the dashboard's Settings page, so
        misconfiguration shows up before a demo rather than during one.
        """
        problems: list[str] = []
        if not self.master_key:
            problems.append(
                "MASTER_KEY is not set - credentials will be encrypted with an ephemeral "
                "key and become unreadable when this process restarts. "
                "Generate one with: python -m scripts.generate_key"
            )
        if not self.livekit_configured:
            problems.append(
                "LiveKit is not configured (LIVEKIT_URL / LIVEKIT_API_KEY / "
                "LIVEKIT_API_SECRET). Live calls cannot be placed."
            )
        if not self.sip_trunk_id:
            problems.append("SIP_TRUNK_ID is not set - outbound PSTN calls will fail.")
        if self.is_production and not self.api_key:
            problems.append("API_KEY is not set - the control plane API is unauthenticated.")
        return problems


@functools.lru_cache
def get_settings() -> Settings:
    """Process-wide settings singleton."""
    settings = Settings()
    settings.recordings_dir.mkdir(parents=True, exist_ok=True)
    db_path = REPO_ROOT / "data"
    db_path.mkdir(parents=True, exist_ok=True)
    return settings
