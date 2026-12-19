"""Requests an admin makes to see whether a provider works.

They are not part of any call and cost next to nothing, so nothing is booked for
them. They live here because only this package may build a provider.
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from core.config.enums import Modality
from core.config.schemas import ProviderLink
from core.providers import registry
from core.providers.base import Message, ProviderError, VoiceSettings


async def voices(provider: str, secret: str, options: dict[str, Any], language: str | None) -> list[Any]:
    """A TTS provider's voice catalogue."""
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
