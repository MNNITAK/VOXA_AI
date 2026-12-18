"""Workspaces, users, agents and platform-level provider configuration."""

from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    Index,
    Integer,
    String,
    Text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column, relationship

from control_plane.db.models.base import Base, PlatformMixin, TimestampMixin, WorkspaceMixin, _uuid
from core.config.enums import TrustLevel

if TYPE_CHECKING:
    from control_plane.db.models.calls import Call


# --------------------------------------------------------------------------- #
#  Workspaces
# --------------------------------------------------------------------------- #


class Workspace(Base, TimestampMixin):
    """One customer.

    Created by hand during onboarding - there is deliberately no signup flow.
    The API key on the workspace is what scopes every request to it.
    """

    __tablename__ = "workspaces"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    #: Business type, e.g. "dental". Drives which template the wizard offers.
    industry: Mapped[str] = mapped_column(String(64), default="")
    #: Hashed, never stored in plaintext. Compared with secrets.compare_digest.
    api_key_hash: Mapped[str | None] = mapped_column(String(64), index=True)
    #: Last 4 characters, so an operator can identify a key without seeing it.
    api_key_hint: Mapped[str] = mapped_column(String(16), default="")

    #: Links this workspace to an organisation in the external identity provider.
    #: Nullable because hand-created workspaces predate it and self-hosted
    #: installs never set it - those authenticate with the workspace API key
    #: instead. The workspace id stays the tenant key either way, so adopting a
    #: provider never re-keys the ``workspace_id`` already on every tenant row.
    #: Unique: two workspaces claiming one organisation is not a preference but
    #: a corruption - ``workspace_for_org`` reads it with ``scalar_one_or_none``
    #: and would raise on the second row, turning every sign-in for that tenant
    #: into a 500. The index is what makes concurrent first-time sign-ins safe.
    #: Nullable, and both SQLite and Postgres permit repeated NULLs, so
    #: hand-created and self-hosted workspaces are unaffected.
    clerk_org_id: Mapped[str | None] = mapped_column(String(64), index=True, unique=True)

    #: IANA zone. No implicit UTC (B9): set at bootstrap from the owner's
    #: browser, NULL until then.
    timezone: Mapped[str | None] = mapped_column(String(64))
    #: sandbox / approved / suspended (A3). New workspaces start in sandbox.
    trust_level: Mapped[str] = mapped_column(
        String(16), default=TrustLevel.SANDBOX, server_default=TrustLevel.SANDBOX.value
    )
    #: Free-form workspace preferences (caps overrides, defaults).
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    #: The user this one-per-user workspace belongs to (scope correction).
    owner_user_id: Mapped[str | None] = mapped_column(String(36), index=True)
    #: What the customer is billed per minute. Recorded per workspace so a
    #: price change never silently re-rates an existing agreement.
    rate_per_minute_usd: Mapped[float] = mapped_column(Float, default=0.045)
    #: Hard ceilings. A workspace past its cap cannot start new calls.
    monthly_minute_cap: Mapped[int | None] = mapped_column(Integer)
    max_concurrent_calls: Mapped[int] = mapped_column(Integer, default=5)

    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    notes: Mapped[str] = mapped_column(Text, default="")


# --------------------------------------------------------------------------- #
#  Users
# --------------------------------------------------------------------------- #


class User(Base, TimestampMixin):
    """A person who signs in to the dashboard.

    Deliberately thin. Identity - password handling, OAuth, verification,
    sessions, and which organisations a person belongs to - lives with the
    external provider; duplicating any of it here would create two sources of
    truth for who someone is.

    This table exists so application rows can reference an author (who created
    this agent, who applied that credit) with a foreign key that survives the
    provider being swapped, and so the admin panel can list customers without a
    network call.

    Membership is *not* stored here: it arrives in the request token, which is
    the only version that cannot go stale. A cached copy could disagree with the
    provider, and a stale membership row is an access-control bug.
    """

    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    #: Subject id from the identity provider. Unique, and the join key when a
    #: request arrives carrying a verified token.
    external_id: Mapped[str] = mapped_column(String(128), nullable=False, unique=True)
    email: Mapped[str] = mapped_column(String(320), default="", index=True)
    name: Mapped[str] = mapped_column(String(160), default="")
    #: Platform staff, not a customer. This is what separates the admin panel
    #: from the customer panel, and it is deliberately a column rather than a
    #: token claim so revoking it takes effect immediately.
    is_platform_admin: Mapped[bool] = mapped_column(Boolean, default=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_seen_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


# --------------------------------------------------------------------------- #
#  Agents
# --------------------------------------------------------------------------- #


class Agent(Base, TimestampMixin, WorkspaceMixin):
    __tablename__ = "agents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="")
    #: Serialised :class:`core.config.schemas.AgentConfig`.
    config: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    #: Bumped on every save so a running call can detect a config change.
    version: Mapped[int] = mapped_column(Integer, default=1)

    calls: Mapped[list["Call"]] = relationship(back_populates="agent")

    __table_args__ = (Index("ix_agents_active", "is_active"),)


# --------------------------------------------------------------------------- #
#  Credentials
# --------------------------------------------------------------------------- #


class Credential(Base, TimestampMixin, PlatformMixin):
    """An encrypted provider API key.

    The plaintext secret is never stored or returned by the API - only
    ``ciphertext`` (Fernet) and a masked hint for the dashboard to display.
    """

    __tablename__ = "credentials"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    provider: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    label: Mapped[str] = mapped_column(String(120), default="")
    ciphertext: Mapped[str] = mapped_column(Text, nullable=False)
    #: e.g. ``sk-…4f2a`` - enough to identify the key without exposing it.
    hint: Mapped[str] = mapped_column(String(32), default="")
    #: Non-secret provider options (Azure region, custom base URL, …).
    settings: Mapped[dict[str, Any]] = mapped_column(JSON, default=dict)
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    last_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_verify_ok: Mapped[bool | None] = mapped_column(Boolean)
    last_verify_error: Mapped[str | None] = mapped_column(Text)


# --------------------------------------------------------------------------- #
#  Provider routing
# --------------------------------------------------------------------------- #


class ProviderProfile(Base, TimestampMixin, PlatformMixin):
    """A named, reusable failover ladder.

    Lets an operator define "Mandarin stack" once and attach it to many agents,
    instead of re-picking providers per agent.
    """

    __tablename__ = "provider_profiles"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    name: Mapped[str] = mapped_column(String(120), nullable=False)
    modality: Mapped[str] = mapped_column(String(16), nullable=False)
    #: Serialised :class:`core.config.schemas.ProviderChain`.
    chain: Mapped[dict[str, Any]] = mapped_column(JSON, nullable=False)
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    description: Mapped[str] = mapped_column(Text, default="")

    __table_args__ = (Index("ix_profiles_modality", "modality"),)
