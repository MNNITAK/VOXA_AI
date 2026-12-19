"""Provider catalogue, and for admins health, failover-chain testing and profiles.

Provider keys are the platform's and shared. Users see what exists and what
suits a language; anything that shows or exercises the keys is under ``/admin``.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import Scope
from control_plane.api.schemas import ChainTestRequest, ProviderProfileIn
from control_plane.db.models import ProviderProfile
from control_plane.db.session import get_session
from control_plane.services import credentials as credential_service
from control_plane.tenancy.queries import locate
from core.config import languages
from core.config.enums import Modality
from core.providers import registry
from core.providers.base import Message, VoiceSettings
from core.providers.chain import BREAKERS

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/providers", tags=["providers"])

#: Mounted under ``/admin``, in system scope.
admin_router = APIRouter(prefix="/providers", tags=["admin"])


@router.get("")
async def list_providers(modality: str | None = Query(default=None)) -> list[dict[str, Any]]:
    """Static catalogue of every registered provider.

    The dashboard renders its provider pickers from this rather than a
    hardcoded list, so a newly registered adapter appears with no frontend
    change.
    """
    return [
        {
            "id": info.id,
            "name": info.name,
            "modality": str(info.modality),
            "models": list(info.models),
            "supports_streaming": info.supports_streaming,
            "supports_realtime": info.supports_realtime,
            "supports_language_detection": info.supports_language_detection,
            "supports_tools": info.supports_tools,
            "supports_voice_listing": info.supports_voice_listing,
            "credential_keys": list(info.credential_keys),
            "docs_url": info.docs_url,
            "pricing": {
                model: {
                    "per_1m_input_tokens": p.per_1m_input_tokens,
                    "per_1m_output_tokens": p.per_1m_output_tokens,
                    "per_1k_characters": p.per_1k_characters,
                    "per_audio_minute": p.per_audio_minute,
                }
                for model, p in info.pricing.items()
            },
        }
        for info in registry.catalogue(modality)
    ]


@admin_router.get("/health")
async def provider_health() -> dict[str, Any]:
    """Live circuit-breaker state.

    This is the operational view: which providers are currently serving, which
    are benched, and how they are performing. Breakers are process-wide, so a
    provider that failed on one call is already known-bad for the next.
    """
    snapshots = BREAKERS.snapshot()
    return {
        "breakers": snapshots,
        "unhealthy": [s["key"] for s in snapshots if s["is_open"]],
        "degraded": [
            s["key"] for s in snapshots if not s["is_open"] and s["consecutive_failures"] > 0
        ],
    }


@admin_router.post("/health/reset")
async def reset_breakers(key: str | None = None) -> dict[str, str]:
    """Manually close a circuit breaker after fixing the underlying problem."""
    BREAKERS.reset(key)
    return {"status": "reset", "key": key or "all"}


@router.get("/voices")
async def list_voices(
    provider: str,
    scope: Scope,
    language: str | None = None,
    session: AsyncSession = Depends(get_session),
) -> list[dict[str, Any]]:
    """Fetch a TTS provider's voice catalogue using the stored credential."""
    if not registry.is_registered(Modality.TTS, provider):
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"'{provider}' is not a TTS provider")

    resolver = await credential_service.load_resolver(session)
    secret = resolver.get(provider, str(Modality.TTS))
    if not secret:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"no credential stored for '{provider}' - add one on the Credentials page"
            if scope.is_platform_admin
            else f"voices from '{provider}' are not available",
        )

    instance = registry.get_class(Modality.TTS, provider)(
        credential=secret, **resolver.options_for(provider)
    )
    try:
        voices = await instance.list_voices(language)
    except Exception as exc:  # noqa: BLE001
        logger.warning("listing %s voices failed: %s", provider, exc)
        detail = f"provider error: {exc}" if scope.is_platform_admin else "the provider did not answer"
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, detail) from exc
    finally:
        await instance.aclose()

    return [
        {
            "id": v.id,
            "name": v.name,
            "provider": v.provider,
            "languages": list(v.languages),
            "gender": v.gender,
            "accent": v.accent,
            "description": v.description,
            "preview_url": v.preview_url,
        }
        for v in voices
    ]


@admin_router.post("/test-chain")
async def test_chain(
    payload: ChainTestRequest, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """Exercise a failover ladder end to end and report per-link results.

    This is what makes the Providers page trustworthy: an operator can prove
    their fallback actually works *before* a live call depends on it, and see
    the real latency of each link.
    """
    try:
        modality = Modality(payload.modality)
    except ValueError as exc:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, f"unknown modality '{payload.modality}'"
        ) from exc

    resolver = await credential_service.load_resolver(session)
    results: list[dict[str, Any]] = []

    for index, link in enumerate(payload.chain.links):
        entry: dict[str, Any] = {
            "rank": index,
            "role": "primary" if index == 0 else f"fallback_{index}",
            "provider": link.provider,
            "model": link.model,
            "enabled": link.enabled,
        }

        if not registry.is_registered(modality, link.provider):
            results.append({**entry, "ok": False, "error": "provider is not registered"})
            continue

        secret = resolver.get(link.provider, str(modality))
        if not secret:
            results.append({**entry, "ok": False, "error": "no credential stored"})
            continue

        instance = registry.get_class(modality, link.provider)(
            credential=secret,
            model=link.model,
            **{**resolver.options_for(link.provider), **registry.link_options(link)},
        )
        started = time.perf_counter()

        try:
            detail = await asyncio.wait_for(
                _probe(modality, instance, payload), timeout=link.timeout_ms / 1000
            )
            results.append(
                {
                    **entry,
                    "ok": True,
                    "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                    **detail,
                }
            )
        except asyncio.TimeoutError:
            results.append(
                {
                    **entry,
                    "ok": False,
                    "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                    "error": f"timed out after {link.timeout_ms}ms",
                }
            )
        except Exception as exc:  # noqa: BLE001
            results.append(
                {
                    **entry,
                    "ok": False,
                    "latency_ms": round((time.perf_counter() - started) * 1000, 1),
                    "error": str(exc),
                }
            )
        finally:
            await instance.aclose()

    healthy = [r for r in results if r.get("ok")]
    return {
        "modality": str(modality),
        "results": results,
        "healthy_links": len(healthy),
        "total_links": len(results),
        # A chain is only really resilient once a fallback is also proven.
        "resilient": len(healthy) >= 2,
        "effective_primary": healthy[0]["provider"] if healthy else None,
    }


async def _probe(modality: Modality, instance: Any, payload: ChainTestRequest) -> dict[str, Any]:
    """Make one real request against a provider and summarise the result."""
    if modality is Modality.LLM:
        response = await instance.generate(
            [
                Message(role="system", content="Reply with exactly: OK"),
                Message(role="user", content="Say OK"),
            ],
            max_tokens=16,
            temperature=0.0,
        )
        return {"sample": response.text.strip()[:120], "model": response.model}

    if modality is Modality.TTS:
        chunk = await instance.synthesize(
            payload.sample,
            voice=VoiceSettings(sample_rate=24_000),
            language=payload.language,
        )
        return {
            "audio_bytes": len(chunk.data),
            "audio_ms": round(chunk.duration_ms, 1),
            "sample_rate": chunk.fmt.sample_rate,
        }

    # STT: opening a stream proves credentials and connectivity without
    # needing us to fabricate speech audio.
    stream = await instance.start_stream(
        language=payload.language, sample_rate=16_000, detect_language=False
    )
    await stream.stop_stream()
    return {"stream": "opened"}


# --------------------------------------------------------------------------- #
#  Reusable chain profiles
# --------------------------------------------------------------------------- #


@admin_router.get("/profiles")
async def list_profiles(
    modality: str | None = None, session: AsyncSession = Depends(get_session)
) -> list[dict[str, Any]]:
    query = select(ProviderProfile).order_by(ProviderProfile.name)
    if modality:
        query = query.where(ProviderProfile.modality == modality)
    rows = (await session.execute(query)).scalars().all()
    return [
        {
            "id": p.id,
            "name": p.name,
            "modality": p.modality,
            "chain": p.chain,
            "description": p.description,
            "is_default": p.is_default,
        }
        for p in rows
    ]


@admin_router.post("/profiles", status_code=status.HTTP_201_CREATED)
async def create_profile(
    payload: ProviderProfileIn, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    profile = ProviderProfile(
        name=payload.name,
        modality=payload.modality,
        chain=payload.chain.model_dump(mode="json"),
        description=payload.description,
        is_default=payload.is_default,
    )
    session.add(profile)
    await session.flush()
    return {"id": profile.id, "name": profile.name}


@admin_router.delete("/profiles/{profile_id}", status_code=status.HTTP_204_NO_CONTENT, response_model=None)
async def delete_profile(
    profile_id: str, session: AsyncSession = Depends(get_session)
) -> None:
    profile = await locate(session, ProviderProfile, profile_id)
    if profile is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "profile not found")
    await session.delete(profile)


@router.get("/recommended")
async def recommended_chains(language: str = "en-US") -> dict[str, Any]:
    """Suggest STT/TTS ladders that actually work well for a language.

    Removes the main trap in a multilingual deployment: picking an
    English-optimised stack for a Mandarin or Arabic agent and only finding out
    on a live call.
    """
    spec = languages.get(language)
    # A language we hear but cannot speak is voiced in its substitute (Hindi
    # for Assamese), so its TTS ladder is the substitute's.
    voice_spec = languages.get(languages.spoken_language(spec.code))
    return {
        "language": spec.code,
        "spoken_as": voice_spec.code,
        "name": spec.name,
        "native_name": spec.native_name,
        "rtl": spec.rtl,
        "stt": [
            {"provider": p, "role": "primary" if i == 0 else f"fallback_{i}"}
            for i, p in enumerate(spec.preferred_stt)
        ],
        "tts": [
            {"provider": p, "role": "primary" if i == 0 else f"fallback_{i}"}
            for i, p in enumerate(voice_spec.preferred_tts)
        ],
    }
