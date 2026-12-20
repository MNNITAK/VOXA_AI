"""Connector accounts, OAuth state, tool policy and audit (migration 0012, §7).

Per-user tokens and keys live encrypted in ``connector_accounts``; app-level
credentials (Google OAuth client, Telegram bot token, …) stay in the
environment. ``oauth_states`` binds an OAuth round trip to the signed-in user
and an HttpOnly cookie nonce (finding 9). ``tool_audit`` is append-only.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    DateTime,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from control_plane.db.models.base import Base, TimestampMixin, WorkspaceMixin, _now, _uuid


class ConnectorAccount(Base, TimestampMixin, WorkspaceMixin):
    __tablename__ = "connector_accounts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False, index=True)
    #: Registry id of the adapter, e.g. ``gcal``, ``telegram``.
    connector_id: Mapped[str] = mapped_column(String(48), nullable=False)
    #: connected / error / revoked.
    status: Mapped[str] = mapped_column(String(16), default="connected", server_default="connected")
    #: oauth / api_key / link_code / none.
    auth_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    #: Fernet ciphertext of the token bundle (access/refresh/api key).
    ciphertext: Mapped[str | None] = mapped_column(Text)
    scopes: Mapped[list[str]] = mapped_column(JSONB, default=list, server_default="[]")
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    account_label: Mapped[str] = mapped_column(String(160), default="default", server_default="default")
    external_account_id: Mapped[str | None] = mapped_column(String(255))
    settings: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    # -- health --
    last_ok_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(Text)
    error_count: Mapped[int] = mapped_column(Integer, default=0, server_default="0")

    __table_args__ = (
        UniqueConstraint(
            "workspace_id", "connector_id", "account_label", name="uq_connector_account_label"
        ),
    )


class OAuthState(Base, WorkspaceMixin):
    __tablename__ = "oauth_states"

    state: Mapped[str] = mapped_column(String(128), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    connector_id: Mapped[str] = mapped_column(String(48), nullable=False)
    #: PKCE verifier (server-side only).
    code_verifier: Mapped[str | None] = mapped_column(String(128))
    #: sha256 of the ``voxa_oauth_nonce`` cookie; the cookie itself is never stored.
    cookie_nonce_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    redirect_to: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ToolPolicy(Base, TimestampMixin, WorkspaceMixin):
    """never / auto / confirm per tool. ``money`` can never be ``auto`` (DB-enforced)."""

    __tablename__ = "tool_policies"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    user_id: Mapped[str | None] = mapped_column(String(36))
    connector_id: Mapped[str] = mapped_column(String(48), nullable=False)
    #: Tool name, or ``*`` for the connector-wide default.
    tool_name: Mapped[str] = mapped_column(String(64), default="*", server_default="*")
    #: read / draft / write / external_send / money.
    tier: Mapped[str] = mapped_column(String(16), nullable=False)
    mode: Mapped[str] = mapped_column(String(8), nullable=False)

    __table_args__ = (
        UniqueConstraint("workspace_id", "connector_id", "tool_name", name="uq_tool_policy"),
        CheckConstraint("mode IN ('never', 'auto', 'confirm')", name="ck_tool_policy_mode"),
        CheckConstraint("NOT (tier = 'money' AND mode = 'auto')", name="ck_tool_policy_money"),
    )


class PendingConfirmation(Base, WorkspaceMixin):
    """A read-back awaiting the caller's affirmative turn (§7.3 step 2)."""

    __tablename__ = "pending_confirmations"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_uuid)
    call_id: Mapped[str | None] = mapped_column(String(36), index=True)
    run_id: Mapped[str | None] = mapped_column(String(36))
    connector_id: Mapped[str] = mapped_column(String(48), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(64), nullable=False)
    #: sha256 of the canonical arguments, so a changed call needs a new read-back.
    args_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    readback: Mapped[str] = mapped_column(Text, nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    consumed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ToolAudit(Base, WorkspaceMixin):
    """Append-only (grant-enforced). Every tool decision and execution (§7.3 step 7)."""

    __tablename__ = "tool_audit"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    user_id: Mapped[str | None] = mapped_column(String(36))
    call_id: Mapped[str | None] = mapped_column(String(36))
    run_id: Mapped[str | None] = mapped_column(String(36))
    connector_id: Mapped[str] = mapped_column(String(48), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(64), nullable=False)
    tier: Mapped[str] = mapped_column(String(16), nullable=False)
    principal: Mapped[str | None] = mapped_column(String(16))
    #: allowed / denied / confirm_requested / confirmed / executed / failed.
    decision: Mapped[str] = mapped_column(String(24), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text)
    #: Arguments with secrets/PINs removed. Never raw PIN digits.
    args_redacted: Mapped[dict[str, Any]] = mapped_column(JSONB, default=dict, server_default="{}")
    result_summary: Mapped[str | None] = mapped_column(Text)
    latency_ms: Mapped[int | None] = mapped_column(Integer)

    __table_args__ = (Index("ix_tool_audit_workspace_occurred", "workspace_id", "occurred_at"),)
