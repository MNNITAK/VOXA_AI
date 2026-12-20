"""Metadata endpoints: enums, languages, defaults, system health.

The dashboard renders every dropdown from these, so adding a role, language or
provider is a backend-only change.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from control_plane.api.deps import Scope
from control_plane.db.session import get_session
from control_plane.services.credentials import platform_warnings
from core.config import languages
from core.config.enums import (
    AgentRole,
    CallOutcome,
    CallStatus,
    Modality,
    Personality,
    ResponseLength,
    Sentiment,
    SpeakingStyle,
    TranslationMode,
)
from core.config.schemas import AgentConfig
from core.config.settings import get_settings
from core.engine.tools import BUILTIN_TOOL_CONFIGS
from core.providers import registry

router = APIRouter(prefix="/meta", tags=["meta"])


def _options(enum_cls: type) -> list[dict[str, str]]:
    """Render an enum as ``{value, label}`` pairs for a select control."""
    return [
        {"value": member.value, "label": member.value.replace("_", " ").title()}
        for member in enum_cls
    ]


@router.get("/enums")
async def enums() -> dict[str, Any]:
    return {
        "roles": _options(AgentRole),
        "personalities": _options(Personality),
        "speaking_styles": _options(SpeakingStyle),
        "response_lengths": _options(ResponseLength),
        "translation_modes": _options(TranslationMode),
        "call_statuses": _options(CallStatus),
        "call_outcomes": _options(CallOutcome),
        "sentiments": _options(Sentiment),
        "modalities": _options(Modality),
    }


@router.get("/languages")
async def supported_languages() -> list[dict[str, Any]]:
    """Every supported locale with its per-provider routing preferences."""
    return [
        {
            "code": spec.code,
            "name": spec.name,
            "native_name": spec.native_name,
            "base": spec.base,
            "flag": spec.flag,
            "rtl": spec.rtl,
            "preferred_stt": list(spec.preferred_stt),
            "preferred_tts": list(spec.preferred_tts),
        }
        for spec in languages.LANGUAGES
    ]


@router.get("/defaults")
async def default_agent_config() -> dict[str, Any]:
    """A fully-populated default config, used to seed the new-agent form."""
    return AgentConfig(name="New Agent").model_dump(mode="json")


@router.get("/templates")
async def agent_templates() -> list[dict[str, Any]]:
    """Ready-made agents by industry, with the questions the wizard should ask.

    The setup flow renders entirely from this, so adding a vertical is a change
    to ``core.config.templates`` and nothing else.
    """
    from core.config import templates

    return templates.catalogue()


@router.post("/templates/{template_id}/build")
async def build_from_template(template_id: str, answers: dict[str, str]) -> dict[str, Any]:
    """Turn wizard answers into a complete agent config, ready to POST."""
    from core.config import templates

    try:
        return templates.build(template_id, answers)
    except ValueError as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc


@router.get("/tools")
async def builtin_tools() -> list[dict[str, Any]]:
    """Builtin tools an operator can enable without writing a webhook."""
    return [
        {
            "name": cfg.name,
            "description": cfg.description,
            "kind": cfg.kind,
            "parameters": [p.model_dump() for p in cfg.parameters],
            "filler_phrase": cfg.filler_phrase,
        }
        for cfg in BUILTIN_TOOL_CONFIGS.values()
    ]


@router.get("/health")
async def system_health(
    scope: Scope, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """Configuration problems that would break a live call, and warnings that could.

    Surfaced in the dashboard's Settings page so misconfiguration is visible
    before a demo rather than during one. What they are is for admins.
    """
    settings = get_settings()
    problems = settings.validate_for_runtime()

    return {
        "status": "degraded" if problems else "ok",
        "environment": settings.environment,
        "problems": problems if scope.is_platform_admin else [],
        "warnings": await platform_warnings(session) if scope.is_platform_admin else [],
        "livekit_configured": settings.livekit_configured,
        "sip_configured": bool(settings.sip_trunk_id),
        "master_key_set": bool(settings.master_key),
        "auth_mode": settings.auth_mode,
        "providers_registered": {
            "stt": len(registry.catalogue(Modality.STT)),
            "tts": len(registry.catalogue(Modality.TTS)),
            "llm": len(registry.catalogue(Modality.LLM)),
        },
    }
