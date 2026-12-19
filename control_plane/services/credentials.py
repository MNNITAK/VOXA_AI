"""Credential vault service.

Bridges the encrypted store to the engine's
:class:`~core.providers.registry.CredentialResolver` protocol, so the voice
engine asks for "the Deepgram key" and neither knows nor cares that it came from
an encrypted database row.
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.crypto import decrypt, encrypt, mask
from control_plane.db.models import Credential
from core.config import languages
from core.config.enums import Modality, STTProviderId
from core.config.schemas import AgentConfig, with_stt_backup
from core.providers import registry
from core.providers.base import ProviderError

logger = logging.getLogger(__name__)


class VaultCredentialResolver:
    """Snapshot of decrypted credentials for one call.

    Decryption happens once when a call starts, not per provider request: the
    resolver is consulted on the audio path and a database round trip there
    would be a latency bug waiting to happen.
    """

    def __init__(self, secrets: dict[str, str], settings: dict[str, dict[str, Any]] | None = None):
        self._secrets = secrets
        self._settings = settings or {}

    def get(self, provider_id: str, modality: str | None = None) -> str | None:
        return self._secrets.get(provider_id.lower())

    def options_for(self, provider_id: str) -> dict[str, Any]:
        """Non-secret provider options (Azure region, custom base URL, …)."""
        return self._settings.get(provider_id.lower(), {})

    def as_dict(self) -> dict[str, str]:
        """Plaintext map, for handing to a worker over the dispatch payload.

        Deliberately explicit rather than letting callers reach into private
        state: every use site is a place secrets leave this process, and should
        be greppable.
        """
        return dict(self._secrets)

    def __len__(self) -> int:
        return len(self._secrets)


async def load_resolver(session: AsyncSession) -> VaultCredentialResolver:
    """Decrypt every active credential into an in-memory resolver."""
    rows = (await session.execute(select(Credential).where(Credential.is_active))).scalars().all()

    secrets: dict[str, str] = {}
    settings: dict[str, dict[str, Any]] = {}
    for row in rows:
        try:
            secrets[row.provider] = decrypt(row.ciphertext)
            settings[row.provider] = row.settings or {}
        except Exception as exc:  # noqa: BLE001
            # One unreadable row must not prevent a call from starting on the
            # providers that *are* readable.
            logger.error("credential for %s could not be decrypted: %s", row.provider, exc)

    return VaultCredentialResolver(secrets, settings)


async def upsert(
    session: AsyncSession,
    provider: str,
    secret: str,
    *,
    label: str = "",
    settings: dict[str, Any] | None = None,
) -> Credential:
    """Store or replace the credential for ``provider``."""
    provider = provider.strip().lower()
    existing = (
        await session.execute(select(Credential).where(Credential.provider == provider))
    ).scalar_one_or_none()

    if existing:
        existing.ciphertext = encrypt(secret)
        existing.hint = mask(secret)
        existing.is_active = True
        # A replaced key invalidates the previous verification result.
        existing.last_verified_at = None
        existing.last_verify_ok = None
        existing.last_verify_error = None
        if label:
            existing.label = label
        if settings is not None:
            existing.settings = settings
        credential = existing
    else:
        credential = Credential(
            provider=provider,
            label=label or provider.title(),
            ciphertext=encrypt(secret),
            hint=mask(secret),
            settings=settings or {},
        )
        session.add(credential)

    await session.flush()
    logger.info("credential stored for %s (%s)", provider, credential.hint)
    return credential


async def delete(session: AsyncSession, provider: str) -> bool:
    row = (
        await session.execute(select(Credential).where(Credential.provider == provider.lower()))
    ).scalar_one_or_none()
    if row is None:
        return False
    await session.delete(row)
    return True


async def verify(session: AsyncSession, provider: str) -> tuple[bool, str | None]:
    """Live-check a stored credential against the provider's API.

    Runs the adapter's own ``health_check``, which is a real authenticated
    request - so a typo'd key fails here rather than mid-call.
    """
    row = (
        await session.execute(select(Credential).where(Credential.provider == provider.lower()))
    ).scalar_one_or_none()
    if row is None:
        return False, "no credential stored"

    try:
        secret = decrypt(row.ciphertext)
    except Exception as exc:  # noqa: BLE001
        row.last_verified_at = datetime.now(timezone.utc)
        row.last_verify_ok = False
        row.last_verify_error = str(exc)
        return False, str(exc)

    ok, error = await _probe(provider, secret, row.settings or {})

    row.last_verified_at = datetime.now(timezone.utc)
    row.last_verify_ok = ok
    row.last_verify_error = error
    return ok, error


async def _probe(provider: str, secret: str, options: dict[str, Any]) -> tuple[bool, str | None]:
    """Try every modality this provider serves; one success is enough."""
    attempted = False
    last_error: str | None = None

    for modality in (Modality.STT, Modality.TTS, Modality.LLM):
        if not registry.is_registered(modality, provider):
            continue
        attempted = True
        cls = registry.get_class(modality, provider)
        instance = cls(credential=secret, **options)
        try:
            if await instance.health_check():
                return True, None
            last_error = "provider rejected the credential"
        except ProviderError as exc:
            last_error = str(exc)
        except Exception as exc:  # noqa: BLE001
            last_error = repr(exc)
        finally:
            await instance.aclose()

    if not attempted:
        return False, f"'{provider}' is not a registered provider"
    return False, last_error


async def status(session: AsyncSession) -> list[dict[str, Any]]:
    """Every registered provider plus whether it has a working credential.

    Returns the full catalogue rather than only configured providers, so the
    dashboard can show what is available to set up next.
    """
    rows = {
        row.provider: row
        for row in (await session.execute(select(Credential))).scalars().all()
    }

    seen: dict[str, dict[str, Any]] = {}
    for info in registry.catalogue():
        entry = seen.setdefault(
            info.id,
            {
                "provider": info.id,
                "name": info.name,
                "modalities": [],
                "configured": False,
                "hint": None,
                "label": None,
                "verified": None,
                "verified_at": None,
                "error": None,
                "env_fallback_keys": list(info.credential_keys),
                "docs_url": info.docs_url,
            },
        )
        entry["modalities"].append(str(info.modality))

        if row := rows.get(info.id):
            entry.update(
                configured=row.is_active,
                hint=row.hint,
                label=row.label,
                verified=row.last_verify_ok,
                verified_at=row.last_verified_at.isoformat() if row.last_verified_at else None,
                error=row.last_verify_error,
            )

    return sorted(seen.values(), key=lambda e: e["provider"])


async def agent_readiness(
    session: AsyncSession, config: dict[str, Any]
) -> dict[str, Any]:
    """Can this agent actually place a call with the credentials on file?

    A chain needs *one* usable link, not all of them - a dead fallback is
    exactly what failover exists for. But a chain where nothing is configured
    can never serve, and a call using it connects to silence. Surfacing this in
    the API lets the dashboard warn before an operator dials.
    """
    rows = (
        await session.execute(select(Credential).where(Credential.is_active))
    ).scalars().all()
    configured = {row.provider for row in rows}

    missing: dict[str, list[str]] = {}
    for modality in ("stt", "tts", "llm"):
        links = (config.get(modality) or {}).get("links") or []
        providers = [l["provider"] for l in links if l.get("enabled", True)]
        if providers and not any(p in configured for p in providers):
            missing[modality] = providers

    warning = None
    if "stt" not in missing:
        with contextlib.suppress(ValidationError):
            warning = stt_backup_warning(AgentConfig.model_validate(config), _usable(rows))
    return {
        "ready": not missing,
        "missing_credentials": missing,
        "warnings": [warning] if warning else [],
    }


def _usable(rows: Iterable[Credential]) -> set[str]:
    """STT providers the worker would find a key for that is not known to be bad."""
    vault = {row.provider: row.last_verify_ok is not False for row in rows}
    env = registry.EnvCredentialResolver()
    return {
        info.id
        for info in registry.catalogue(Modality.STT)
        # The vault wins, as in the worker, even if its key is the bad one.
        if vault.get(info.id, bool(env.get(info.id, str(Modality.STT))))
    }


def stt_backup_warning(config: AgentConfig, usable: set[str]) -> str | None:
    """Why a failing STT provider would end this agent's calls, or ``None``."""
    chain = [link.provider for link in with_stt_backup(config).stt.enabled_links()]
    serving = [provider for provider in dict.fromkeys(chain) if provider in usable]
    if len(serving) > 1:
        return None
    if not serving:
        return "Speech recognition has no working key. Calls cannot run. Check the Credentials page."
    name = next(info.name for info in registry.catalogue(Modality.STT) if info.id == serving[0])
    warning = (
        f"Speech recognition has no backup: only {name} is available. If it fails during a "
        "call, the agent apologises and hangs up."
    )
    spoken = languages.get(config.language.input_language)
    if STTProviderId.DEEPGRAM in usable:
        if STTProviderId.DEEPGRAM not in spoken.provider_codes:
            return f"{warning} Deepgram does not cover {spoken.name}."
        return f"{warning} Deepgram is switched off for this agent."
    return f"{warning} Add a working Deepgram key on the Credentials page to switch the backup on."


async def platform_warnings(session: AsyncSession) -> list[str]:
    """What an admin should know about the keys every agent shares."""
    rows = (await session.execute(select(Credential).where(Credential.is_active))).scalars().all()
    warning = stt_backup_warning(AgentConfig(name="default"), _usable(rows))
    return [warning] if warning else []
