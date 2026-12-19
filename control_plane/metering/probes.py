"""Requests an admin makes to see whether a provider works.

They are not part of any call. Each test is booked at a flat :data:`PROBE_USD`
in the platform's pool, speech-to-text included, and refused like any other
spending. They live here because only this package may build a provider.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any

from control_plane.db.locks import lock_lines
from control_plane.db.models import PLATFORM_WORKSPACE_ID
from control_plane.db.session import session_scope
from control_plane.metering import brakes, pools
from control_plane.metering.ledger import upsert_usage
from control_plane.metering.pools import BudgetExceeded
from control_plane.tenancy.scope import system_scope
from core.config.enums import Modality, UsageCategory, UsagePool, UsageSourceKind
from core.config.schemas import ProviderLink
from core.providers import registry
from core.providers.base import Message, ProviderError, VoiceSettings
from core.utils.clock import system_clock


#: More than any of these requests costs.
PROBE_USD = 0.002


async def _book(purpose: str) -> None:
    """In a transaction of its own, so that no lock is held while the provider answers."""
    now = system_clock.now()
    refused = ""
    with system_scope("metering.probes"):
        async with session_scope() as session:
            await lock_lines(session)
            left = await pools.remaining(
                session, workspace_id=PLATFORM_WORKSPACE_ID, pool=UsagePool.PLATFORM, at=now
            )
            if await brakes.stopped(session, now):
                refused = "DIALING_PAUSED"
            elif left.pool_usd < PROBE_USD:
                refused = "GLOBAL_POOL_EXHAUSTED"
            else:
                await upsert_usage(
                    session, workspace_id=PLATFORM_WORKSPACE_ID, at=now, source_kind=UsageSourceKind.PROBE,
                    source_id=f"{purpose}:{uuid.uuid4()}", category=UsageCategory.USD, pool=UsagePool.PLATFORM,
                    amount=PROBE_USD,
                )
                await brakes.warn_lifetime(session, now)
    if refused:
        raise BudgetExceeded(refused, "the provider was not asked")


async def voices(provider: str, secret: str, options: dict[str, Any], language: str | None) -> list[Any]:
    """A TTS provider's voice catalogue. Free, and open to every user: booking it would
    let one of them use up the budget that verification calls need."""
    instance = registry.get_class(Modality.TTS, provider)(credential=secret, **options)
    try:
        return await instance.list_voices(language)
    finally:
        await instance.aclose()


async def check_credential(provider: str, secret: str, options: dict[str, Any]) -> tuple[bool, str | None]:
    """Try every modality this provider serves; one success is enough."""
    attempted = False
    last_error: str | None = None

    for modality in (Modality.STT, Modality.TTS, Modality.LLM):
        if not registry.is_registered(modality, provider):
            continue
        attempted = True
        try:
            await _book("credential")
        except BudgetExceeded as exc:
            return False, str(exc)
        instance = registry.get_class(modality, provider)(credential=secret, **options)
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


async def try_link(
    modality: Modality, link: ProviderLink, secret: str, options: dict[str, Any], *,
    sample: str, language: str | None,
) -> dict[str, Any]:
    """One real request against one link of a chain: ``ok``, its latency, and what came back."""
    try:
        await _book(str(modality))
    except BudgetExceeded as exc:
        return {"latency_ms": 0.0, "ok": False, "error": str(exc)}
    instance = registry.get_class(modality, link.provider)(
        credential=secret, model=link.model, **{**options, **registry.link_options(link)}
    )
    started = time.perf_counter()
    try:
        found = {
            "ok": True,
            **await asyncio.wait_for(
                _exercise(modality, instance, sample, language), timeout=link.timeout_ms / 1000
            ),
        }
    except asyncio.TimeoutError:
        found = {"ok": False, "error": f"timed out after {link.timeout_ms}ms"}
    except Exception as exc:  # noqa: BLE001
        found = {"ok": False, "error": str(exc)}
    finally:
        latency_ms = round((time.perf_counter() - started) * 1000, 1)
        await instance.aclose()
    return {"latency_ms": latency_ms, **found}


async def _exercise(modality: Modality, instance: Any, sample: str, language: str | None) -> dict[str, Any]:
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
            sample,
            voice=VoiceSettings(sample_rate=24_000),
            language=language,
        )
        return {
            "audio_bytes": len(chunk.data),
            "audio_ms": round(chunk.duration_ms, 1),
            "sample_rate": chunk.fmt.sample_rate,
        }

    # STT: opening a stream proves credentials and connectivity without
    # needing us to fabricate speech audio.
    stream = await instance.start_stream(
        language=language, sample_rate=16_000, detect_language=False
    )
    await stream.stop_stream()
    return {"stream": "opened"}
