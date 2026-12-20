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

#: The docker compose ``postgres`` service, as reached from the host.
DEFAULT_DATABASE_URL = "postgresql+asyncpg://voiceos:voiceos@127.0.0.1:5432/voiceos"

#: Shortest shared secret accepted outside development.
MIN_SECRET_LENGTH = 32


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
    #: Retired. The old dashboard handed this key to browsers, so nothing
    #: accepts it any more. Read only to refuse starting an install that still
    #: relies on it, and to refuse reusing it as another secret.
    api_key: str | None = None
    #: Shared secret for worker → control-plane calls (``/internal/v1``, sent as
    #: ``X-Service-Token``). Those routes return decrypted provider keys, so
    #: they stay closed while this is unset, in development too.
    service_token: str | None = None

    # -- crypto ------------------------------------------------------------
    #: Fernet key encrypting the credential vault. MUST be set and backed up in
    #: production - losing it means losing every stored provider credential.
    master_key: str | None = None

    # -- identity ----------------------------------------------------------
    #: Which identity backend verifies dashboard sign-ins.
    #:
    #: ``none``  - no user identity. Local development only: the API is open to
    #:             whoever can reach it (see :attr:`open_access`). Any other
    #:             environment refuses to start.
    #: ``stub``  - development only. Accepts unsigned tokens so the tenancy work
    #:             is testable before an identity provider exists. Refuses to
    #:             load outside development.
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
    #: Where the worker keeps call reports the control plane has not stored yet.
    worker_spool_dir: Path = REPO_ROOT / "data" / "spool"

    # -- engine tuning -----------------------------------------------------
    #: Live calls of the whole platform: dialled, inbound and browser.
    max_concurrent_calls: int = 5
    #: Retain raw per-frame audio metrics. Verbose; useful when tuning barge-in.
    debug_audio_metrics: bool = False

    # ======================================================================
    #  Phase 1 public beta (ARCHITECTURE §16.2). Declared in W0-1 so every
    #  workstream reads one definition; most are consumed by later work.
    # ======================================================================

    # -- access ------------------------------------------------------------
    #: Operator key for CLI/admin scripts only; never handed to a browser (S1).
    admin_api_key: str | None = None
    #: Shared secret the dashboard proxy sends as ``X-Proxy-Auth`` (§9.2).
    proxy_secret: str | None = None
    #: Comma-separated addresses whose ``X-Forwarded-For`` is trusted (Caddy).
    trusted_proxies: str = ""
    #: Comma-separated Clerk ``azp`` values accepted on JWTs (S5).
    auth_authorized_parties: str = ""
    #: May a stranger create an account? Read :attr:`signup_allowed`: unset means
    #: only in local development. Existing users are never affected.
    signup_open: bool | None = None
    #: Comma-separated Clerk user ids (``user_…``) that may sign up even while it
    #: is closed or today's limit is reached; the owner's own goes here.
    signup_allowed_users: str = ""
    #: New accounts in any 24 hours, over the whole platform.
    max_new_workspaces_per_day: int = 100

    # -- domain --------------------------------------------------------------
    domain: str | None = None
    acme_email: str | None = None
    public_base_url: str | None = None

    # -- telephony -----------------------------------------------------------
    #: E.164 of the platform's shared DID (A4): personal_self, verification and
    #: admin calls only. Migration 0007 moves it to the ``platform`` workspace.
    shared_did: str | None = None
    #: ``livekit`` (real calls) or ``fake`` (no network; forced under pytest).
    telephony_backend: str = "livekit"
    #: Dial, analyse and reconcile inside this process. Off only where another
    #: process does it: without them queued calls are never placed.
    background_loops: bool = True

    # -- compliance defaults ---------------------------------------------------
    default_timezone: str = "Asia/Kolkata"
    #: Comma-separated E.164 prefixes the gate allows (``COUNTRY_NOT_ALLOWED``).
    allowed_dial_prefixes: str = "+91"
    #: Recipient-local calling hours, ``HH:MM-HH:MM`` (wrap-around allowed).
    calling_window: str = "09:00-21:00"
    helpline_number: str = "14416"
    compliance_allow_promotional: bool = False
    #: Calls to one phone from every workspace together, in any 24 hours and 7
    #: days. A user's own verified phones have their own cap (``self_phone_daily_calls``).
    freq_cap_24h: int = 3
    freq_cap_7d: int = 7

    #: A transferred call (SIP REFER) leaves us: nothing of ours can end it or
    #: learn how long it lasted. Off until the second leg is bridged with a limit.
    transfers_enabled: bool = False
    #: Transfers to ``helpline_number`` per workspace and day. They are booked,
    #: but no budget stops them.
    helpline_daily_transfers: int = 2

    # -- global pools, USD per day (§6.7) ---------------------------------------
    # Together they fit a prepaid phone balance of about Rs 475.
    pool_self_usd: float = 0.60
    pool_sandbox_usd: float = 0.30
    #: 0: an approved workspace calls nobody until an admin opens this pool.
    pool_approved_usd: float = 0.0
    pool_platform_usd: float = 0.20
    #: USD ever, over every pool. Only an admin raises it, after a top-up.
    lifetime_cap_usd: float = 4.50
    global_daily_calls: int = 40
    global_hourly_spike_usd: float = 0.75

    # -- per-user caps (§6.7) ----------------------------------------------------
    self_daily_calls: int = 20
    self_daily_minutes: int = 40
    self_daily_usd: float = 0.15
    #: The share of the self budget, per user and of the pool, that calls without a PIN to
    #: one's own business agent leave for reminders and wake-ups.
    self_reserve: float = Field(default=0.5, ge=0, le=1)
    sandbox_daily_usd: float = 0.25
    approved_daily_calls: int = 50
    approved_daily_minutes: int = 120
    approved_daily_usd: float = 3.0
    ws_daily_unique_targets: int = 30
    #: Calls per day to one verified phone, whoever makes them.
    self_phone_daily_calls: int = 30
    #: Browser calls per day for a sandbox workspace.
    web_daily_calls: int = 10
    #: What a minute of a call is assumed to cost until its real cost is known:
    #: line, speech and language model together. Too low lets a budget be overrun.
    #: 0 would make every budget endless, so it is refused.
    call_cost_per_minute_usd: float = Field(0.03, gt=0, allow_inf_nan=False)
    #: Share of global concurrency reserved for personal_self calls.
    personal_reserve_pct: int = 50
    #: Hard ceiling on any call's duration, applied when compiling a plan.
    max_call_seconds: int = 300

    # -- verification and PIN (§11.1, §7.3) --------------------------------------
    verify_per_target_daily: int = 2
    verify_per_ws_daily: int = 3
    #: In any 7 days: to one phone from every account together, and by one account.
    verify_per_target_weekly: int = 3
    verify_per_ws_weekly: int = 5
    claim_cooling_off_h: int = 72
    pin_min_digits: int = 6
    pin_daily_max_fails: int = 20

    # -- LLM / embeddings ----------------------------------------------------------
    #: ``provider:model`` for post-call analysis, through MeteredLLM (A11).
    analysis_llm: str = "groq:openai/gpt-oss-20b"
    embedder_url: str = "http://embedder:8100"
    #: Longer than this and a search on a call goes by words alone.
    embedder_timeout_ms: int = Field(150, ge=10, le=5_000)
    #: ``provider:model`` for the rest, through MeteredLLM. Blank: ``analysis_llm``.
    scoring_llm: str | None = None
    builder_llm: str | None = None
    knowledge_llm: str | None = None

    # -- notes, tasks, knowledge, builder: limits per workspace (§11) ----------------
    notes_max: int = Field(2_000, ge=0)
    tasks_max_open: int = Field(500, ge=0)
    reminders_max_active: int = Field(50, ge=0)
    knowledge_max_sources: int = Field(20, ge=0)
    knowledge_max_bytes: int = Field(5 * 1024 * 1024, ge=0)
    leads_import_max_rows: int = Field(2_000, ge=0)
    #: Agents written by the model, per day.
    builder_daily_drafts: int = Field(5, ge=0)
    #: Simulated calls per quality check, and checks per day.
    sim_max_calls: int = Field(10, ge=1, le=50)
    sim_daily_runs: int = Field(3, ge=0)
    #: USD a single check may spend on the model. The shared budgets apply as well.
    sim_run_usd: float = Field(0.02, ge=0, allow_inf_nan=False)
    #: USD an overnight list may spend on the model, and all lists of a workspace
    #: in a day. The shared budgets apply as well.
    overnight_run_usd: float = Field(0.03, ge=0, allow_inf_nan=False)
    overnight_daily_usd: float = Field(0.06, ge=0, allow_inf_nan=False)

    # -- connectors: app-level credentials (§7.1) ----------------------------------
    telegram_bot_token: str | None = None
    telegram_webhook_secret: str | None = None
    telegram_bot_username: str | None = None
    google_oauth_client_id: str | None = None
    google_oauth_client_secret: str | None = None
    spotify_client_id: str | None = None
    spotify_client_secret: str | None = None
    platform_rapidapi_key: str | None = None
    platform_razorpay_key_id: str | None = None
    platform_razorpay_key_secret: str | None = None
    platform_razorpay_webhook_secret: str | None = None

    # -- feature flags ---------------------------------------------------------------
    gmail_read: bool = False
    connector_swiggy: bool = False
    #: Their terms are for the owner to decide on; see docs/HUMAN_TODO.md.
    connector_spotify: bool = False
    connector_weather: bool = True

    # -- notifications and ops ---------------------------------------------------------
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = None
    smtp_from: str | None = None
    healthcheck_ping_url: str | None = None
    #: Days to keep events and webhook deliveries, which hold phone numbers and
    #: call summaries. 0 keeps them for good.
    event_retention_days: int = Field(90, ge=0)
    #: Receipts of provider webhooks. Shorter than a provider's retries would
    #: let a repeat count twice.
    webhook_receipt_retention_days: int = Field(180, ge=0)
    #: Finished jobs. Their keys stop a job from being queued twice, so keep them
    #: longer than anything that could ask again.
    job_retention_days: int = Field(30, ge=0)
    backup_gcs_bucket: str | None = None
    admin_telegram_chat_id: str | None = None
    sim_nightly_usd: float = 2.0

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
        "scoring_llm",
        "builder_llm",
        "knowledge_llm",
        "signup_open",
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
        "admin_api_key",
        "proxy_secret",
        "domain",
        "acme_email",
        "public_base_url",
        "shared_did",
        "telegram_bot_token",
        "telegram_webhook_secret",
        "telegram_bot_username",
        "google_oauth_client_id",
        "google_oauth_client_secret",
        "spotify_client_id",
        "spotify_client_secret",
        "platform_rapidapi_key",
        "platform_razorpay_key_id",
        "platform_razorpay_key_secret",
        "platform_razorpay_webhook_secret",
        "smtp_host",
        "smtp_username",
        "smtp_password",
        "smtp_from",
        "healthcheck_ping_url",
        "backup_gcs_bucket",
        "admin_telegram_chat_id",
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

    @staticmethod
    def _csv(value: str) -> list[str]:
        return [item.strip() for item in (value or "").split(",") if item.strip()]

    @property
    def trusted_proxy_list(self) -> list[str]:
        return self._csv(self.trusted_proxies)

    @property
    def authorized_party_list(self) -> list[str]:
        return self._csv(self.auth_authorized_parties)

    @property
    def signup_allowed(self) -> bool:
        return self.is_local if self.signup_open is None else self.signup_open

    @property
    def signup_allowed_user_list(self) -> list[str]:
        return self._csv(self.signup_allowed_users)

    @property
    def allowed_dial_prefix_list(self) -> list[str]:
        return self._csv(self.allowed_dial_prefixes)

    @property
    def fake_telephony(self) -> bool:
        """True when no real call may be placed (§1.1 rule 7).

        ``TELEPHONY_BACKEND=fake`` selects it; running under pytest forces it
        regardless, so a misconfigured test environment still cannot dial.
        """
        import os

        return self.telephony_backend.strip().lower() == "fake" or bool(
            os.environ.get("PYTEST_CURRENT_TEST")
        )

    @property
    def is_production(self) -> bool:
        """Everything that is not explicitly local, ``staging`` and typos included."""
        return not self.is_local

    @property
    def is_local(self) -> bool:
        """Development or test. Anything unrecognised counts as deployed.

        Listed this way round so a typo in ``ENVIRONMENT`` closes the API
        instead of opening it.
        """
        return self.environment.strip().lower() in {"development", "dev", "local", "test"}

    @property
    def open_access(self) -> bool:
        """True when the API serves requests that carry no credentials.

        Only for local development with no identity provider chosen. Compared
        with the raw setting, because :attr:`auth_mode` also answers ``none``
        for a provider name it does not recognise. A leftover ``API_KEY`` means
        somebody meant this install to be closed, so it is never open.
        """
        chosen = (self.auth_provider or "none").strip().lower()
        return (
            self.is_local
            and chosen == "none"
            and not self.admin_api_key
            and not self.api_key
        )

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
        if mode == "stub" and not self.is_local:
            logger.error(
                "AUTH_PROVIDER=stub is refused outside development (it accepts "
                "unsigned tokens). Falling back to 'none'."
            )
            return "none"
        return mode

    def access_problems(self) -> list[str]:
        """Reasons a deployed control plane must not start (§2.1 S1, S3, S5).

        Outside local development the API is reachable from the internet, so a
        missing setting here means an open door. Locally the only problem is a
        leftover ``API_KEY``: it used to close the API and no longer does.
        """
        if self.is_local:
            if self.api_key and self.auth_mode != "clerk":
                return [
                    "API_KEY is set, but it no longer protects the API. If anyone else can "
                    "reach this server, set ENVIRONMENT=production and the sign-in settings "
                    "it asks for. On your own machine, delete API_KEY; scripts that sent it "
                    "can use a new ADMIN_API_KEY."
                ]
            return []

        problems: list[str] = []
        if self.auth_mode != "clerk":
            problems.append("AUTH_PROVIDER must be 'clerk': dashboard users cannot be verified.")
        if not self.auth_issuer:
            problems.append("AUTH_ISSUER is not set: tokens from any issuer would be accepted.")
        if not self.authorized_party_list:
            problems.append(
                "AUTH_AUTHORIZED_PARTIES is not set: tokens issued for another site "
                "would be accepted."
            )

        for name, value in (
            ("SERVICE_TOKEN", self.service_token),
            ("PROXY_SECRET", self.proxy_secret),
        ):
            if not value:
                problems.append(f"{name} is not set.")

        secrets = {
            "SERVICE_TOKEN": self.service_token,
            "PROXY_SECRET": self.proxy_secret,
            "ADMIN_API_KEY": self.admin_api_key,
        }
        for name, value in secrets.items():
            if value and len(value) < MIN_SECRET_LENGTH:
                problems.append(f"{name} must be at least {MIN_SECRET_LENGTH} characters.")
        used = [v for v in (*secrets.values(), self.api_key) if v]
        if len(used) != len(set(used)):
            problems.append(
                "SERVICE_TOKEN, PROXY_SECRET, ADMIN_API_KEY and the retired API_KEY "
                "must all be different values."
            )
        return problems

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
        if not self.service_token:
            problems.append(
                "SERVICE_TOKEN is not set - the worker cannot fetch call plans, so no "
                "call will connect. Set the same value for the API and the worker."
            )
        if self.api_key:
            problems.append("API_KEY is retired and ignored. Remove it from the environment.")
        problems.extend(self.access_problems())
        return problems


@functools.lru_cache
def get_settings() -> Settings:
    """Process-wide settings singleton."""
    settings = Settings()
    settings.recordings_dir.mkdir(parents=True, exist_ok=True)
    db_path = REPO_ROOT / "data"
    db_path.mkdir(parents=True, exist_ok=True)
    return settings
