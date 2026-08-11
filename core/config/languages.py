"""Language and locale registry.

The multilingual story is entirely data-driven: each :class:`LanguageSpec`
records the locale plus the *provider-specific* language codes, because every
vendor spells the same language differently (Deepgram wants ``zh-CN``, Azure
wants ``zh-CN`` too, Google wants ``cmn-Hans-CN``, ElevenLabs wants ``zh``).

Adding a new language means appending one entry to ``LANGUAGES`` - no engine,
API or dashboard code changes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable

from core.config.enums import STTProviderId, TTSProviderId


@dataclass(frozen=True)
class LanguageSpec:
    """A supported conversation language."""

    #: BCP-47 locale, e.g. ``zh-CN``. This is the canonical id used everywhere.
    code: str
    #: English display name.
    name: str
    #: Endonym, shown in the dashboard next to the English name.
    native_name: str
    #: ISO 639-1 base language, e.g. ``zh``.
    base: str
    #: Emoji flag for the locale's primary region (UI affordance only).
    flag: str
    #: Written right-to-left - the dashboard mirrors transcript alignment.
    rtl: bool = False
    #: Per-provider language code overrides. Falls back to ``code``.
    provider_codes: dict[str, str] = field(default_factory=dict)
    #: Providers known to transcribe this language well, best first.
    preferred_stt: tuple[str, ...] = ()
    #: Providers known to synthesise this language well, best first.
    preferred_tts: tuple[str, ...] = ()

    def code_for(self, provider: str) -> str:
        """Return the language code this ``provider`` expects."""
        return self.provider_codes.get(provider, self.code)


# --------------------------------------------------------------------------- #
#  Registry
# --------------------------------------------------------------------------- #

LANGUAGES: tuple[LanguageSpec, ...] = (
    LanguageSpec(
        code="en-US",
        name="English (United States)",
        native_name="English",
        base="en",
        flag="🇺🇸",
        provider_codes={
            STTProviderId.DEEPGRAM: "en-US",
            STTProviderId.GOOGLE: "en-US",
            TTSProviderId.ELEVENLABS: "en",
            TTSProviderId.CARTESIA: "en",
        },
        preferred_stt=(STTProviderId.DEEPGRAM, STTProviderId.ASSEMBLYAI, STTProviderId.OPENAI),
        preferred_tts=(TTSProviderId.ELEVENLABS, TTSProviderId.CARTESIA, TTSProviderId.OPENAI),
    ),
    LanguageSpec(
        code="en-GB",
        name="English (United Kingdom)",
        native_name="English",
        base="en",
        flag="🇬🇧",
        provider_codes={
            STTProviderId.DEEPGRAM: "en-GB",
            TTSProviderId.ELEVENLABS: "en",
            TTSProviderId.CARTESIA: "en",
        },
        preferred_stt=(STTProviderId.DEEPGRAM, STTProviderId.ASSEMBLYAI),
        preferred_tts=(TTSProviderId.ELEVENLABS, TTSProviderId.CARTESIA),
    ),
    LanguageSpec(
        code="en-IN",
        name="English (India)",
        native_name="English",
        base="en",
        flag="🇮🇳",
        provider_codes={
            STTProviderId.DEEPGRAM: "en-IN",
            STTProviderId.SARVAM: "en-IN",
            TTSProviderId.ELEVENLABS: "en",
            TTSProviderId.SARVAM: "en-IN",
        },
        preferred_stt=(STTProviderId.DEEPGRAM, STTProviderId.SARVAM),
        preferred_tts=(TTSProviderId.SARVAM, TTSProviderId.ELEVENLABS),
    ),
    LanguageSpec(
        code="zh-CN",
        name="Chinese (Mandarin, Simplified)",
        native_name="中文（普通话）",
        base="zh",
        flag="🇨🇳",
        provider_codes={
            STTProviderId.DEEPGRAM: "zh-CN",
            STTProviderId.GOOGLE: "cmn-Hans-CN",
            STTProviderId.AZURE: "zh-CN",
            STTProviderId.OPENAI: "zh",
            TTSProviderId.ELEVENLABS: "zh",
            TTSProviderId.CARTESIA: "zh",
            TTSProviderId.AZURE: "zh-CN",
        },
        preferred_stt=(STTProviderId.AZURE, STTProviderId.DEEPGRAM, STTProviderId.OPENAI),
        preferred_tts=(TTSProviderId.ELEVENLABS, TTSProviderId.AZURE, TTSProviderId.OPENAI),
    ),
    LanguageSpec(
        code="zh-TW",
        name="Chinese (Mandarin, Traditional)",
        native_name="中文（繁體）",
        base="zh",
        flag="🇹🇼",
        provider_codes={
            STTProviderId.DEEPGRAM: "zh-TW",
            STTProviderId.GOOGLE: "cmn-Hant-TW",
            STTProviderId.AZURE: "zh-TW",
            STTProviderId.OPENAI: "zh",
            TTSProviderId.ELEVENLABS: "zh",
            TTSProviderId.AZURE: "zh-TW",
        },
        preferred_stt=(STTProviderId.AZURE, STTProviderId.GOOGLE),
        preferred_tts=(TTSProviderId.AZURE, TTSProviderId.ELEVENLABS),
    ),
    LanguageSpec(
        code="yue-HK",
        name="Chinese (Cantonese)",
        native_name="粵語",
        base="yue",
        flag="🇭🇰",
        provider_codes={
            STTProviderId.GOOGLE: "yue-Hant-HK",
            STTProviderId.AZURE: "zh-HK",
            STTProviderId.OPENAI: "yue",
            TTSProviderId.AZURE: "zh-HK",
            TTSProviderId.ELEVENLABS: "zh",
        },
        preferred_stt=(STTProviderId.AZURE, STTProviderId.GOOGLE),
        preferred_tts=(TTSProviderId.AZURE,),
    ),
    LanguageSpec(
        code="hi-IN",
        name="Hindi",
        native_name="हिन्दी",
        base="hi",
        flag="🇮🇳",
        provider_codes={
            STTProviderId.DEEPGRAM: "hi",
            STTProviderId.SARVAM: "hi-IN",
            STTProviderId.GOOGLE: "hi-IN",
            STTProviderId.OPENAI: "hi",
            TTSProviderId.ELEVENLABS: "hi",
            TTSProviderId.SARVAM: "hi-IN",
        },
        preferred_stt=(STTProviderId.SARVAM, STTProviderId.DEEPGRAM, STTProviderId.OPENAI),
        preferred_tts=(TTSProviderId.SARVAM, TTSProviderId.ELEVENLABS),
    ),
    LanguageSpec(
        code="ar-SA",
        name="Arabic (Modern Standard)",
        native_name="العربية",
        base="ar",
        flag="🇸🇦",
        rtl=True,
        provider_codes={
            STTProviderId.GOOGLE: "ar-SA",
            STTProviderId.AZURE: "ar-SA",
            STTProviderId.OPENAI: "ar",
            TTSProviderId.ELEVENLABS: "ar",
            TTSProviderId.AZURE: "ar-SA",
        },
        preferred_stt=(STTProviderId.AZURE, STTProviderId.OPENAI, STTProviderId.GOOGLE),
        preferred_tts=(TTSProviderId.ELEVENLABS, TTSProviderId.AZURE),
    ),
    LanguageSpec(
        code="ar-AE",
        name="Arabic (Gulf)",
        native_name="العربية",
        base="ar",
        flag="🇦🇪",
        rtl=True,
        provider_codes={
            STTProviderId.AZURE: "ar-AE",
            STTProviderId.OPENAI: "ar",
            TTSProviderId.ELEVENLABS: "ar",
            TTSProviderId.AZURE: "ar-AE",
        },
        preferred_stt=(STTProviderId.AZURE, STTProviderId.OPENAI),
        preferred_tts=(TTSProviderId.ELEVENLABS, TTSProviderId.AZURE),
    ),
    LanguageSpec(
        code="es-ES",
        name="Spanish (Spain)",
        native_name="Español",
        base="es",
        flag="🇪🇸",
        provider_codes={
            STTProviderId.DEEPGRAM: "es",
            STTProviderId.OPENAI: "es",
            TTSProviderId.ELEVENLABS: "es",
            TTSProviderId.CARTESIA: "es",
        },
        preferred_stt=(STTProviderId.DEEPGRAM, STTProviderId.OPENAI),
        preferred_tts=(TTSProviderId.ELEVENLABS, TTSProviderId.CARTESIA),
    ),
    LanguageSpec(
        code="es-MX",
        name="Spanish (Latin America)",
        native_name="Español",
        base="es",
        flag="🇲🇽",
        provider_codes={
            STTProviderId.DEEPGRAM: "es-419",
            STTProviderId.OPENAI: "es",
            TTSProviderId.ELEVENLABS: "es",
            TTSProviderId.CARTESIA: "es",
        },
        preferred_stt=(STTProviderId.DEEPGRAM, STTProviderId.OPENAI),
        preferred_tts=(TTSProviderId.ELEVENLABS, TTSProviderId.CARTESIA),
    ),
    LanguageSpec(
        code="fr-FR",
        name="French",
        native_name="Français",
        base="fr",
        flag="🇫🇷",
        provider_codes={
            STTProviderId.DEEPGRAM: "fr",
            STTProviderId.OPENAI: "fr",
            TTSProviderId.ELEVENLABS: "fr",
            TTSProviderId.CARTESIA: "fr",
        },
        preferred_stt=(STTProviderId.DEEPGRAM, STTProviderId.OPENAI),
        preferred_tts=(TTSProviderId.ELEVENLABS, TTSProviderId.CARTESIA),
    ),
    LanguageSpec(
        code="de-DE",
        name="German",
        native_name="Deutsch",
        base="de",
        flag="🇩🇪",
        provider_codes={
            STTProviderId.DEEPGRAM: "de",
            STTProviderId.OPENAI: "de",
            TTSProviderId.ELEVENLABS: "de",
            TTSProviderId.CARTESIA: "de",
        },
        preferred_stt=(STTProviderId.DEEPGRAM, STTProviderId.OPENAI),
        preferred_tts=(TTSProviderId.ELEVENLABS, TTSProviderId.CARTESIA),
    ),
    LanguageSpec(
        code="pt-BR",
        name="Portuguese (Brazil)",
        native_name="Português",
        base="pt",
        flag="🇧🇷",
        provider_codes={
            STTProviderId.DEEPGRAM: "pt-BR",
            STTProviderId.OPENAI: "pt",
            TTSProviderId.ELEVENLABS: "pt",
        },
        preferred_stt=(STTProviderId.DEEPGRAM, STTProviderId.OPENAI),
        preferred_tts=(TTSProviderId.ELEVENLABS, TTSProviderId.CARTESIA),
    ),
    LanguageSpec(
        code="ja-JP",
        name="Japanese",
        native_name="日本語",
        base="ja",
        flag="🇯🇵",
        provider_codes={
            STTProviderId.DEEPGRAM: "ja",
            STTProviderId.OPENAI: "ja",
            TTSProviderId.ELEVENLABS: "ja",
            TTSProviderId.AZURE: "ja-JP",
        },
        preferred_stt=(STTProviderId.DEEPGRAM, STTProviderId.AZURE, STTProviderId.OPENAI),
        preferred_tts=(TTSProviderId.ELEVENLABS, TTSProviderId.AZURE),
    ),
    LanguageSpec(
        code="ko-KR",
        name="Korean",
        native_name="한국어",
        base="ko",
        flag="🇰🇷",
        provider_codes={
            STTProviderId.DEEPGRAM: "ko",
            STTProviderId.OPENAI: "ko",
            TTSProviderId.ELEVENLABS: "ko",
            TTSProviderId.AZURE: "ko-KR",
        },
        preferred_stt=(STTProviderId.DEEPGRAM, STTProviderId.AZURE),
        preferred_tts=(TTSProviderId.ELEVENLABS, TTSProviderId.AZURE),
    ),
    LanguageSpec(
        code="id-ID",
        name="Indonesian",
        native_name="Bahasa Indonesia",
        base="id",
        flag="🇮🇩",
        provider_codes={
            STTProviderId.DEEPGRAM: "id",
            STTProviderId.OPENAI: "id",
            TTSProviderId.ELEVENLABS: "id",
        },
        preferred_stt=(STTProviderId.DEEPGRAM, STTProviderId.OPENAI),
        preferred_tts=(TTSProviderId.ELEVENLABS,),
    ),
    LanguageSpec(
        code="vi-VN",
        name="Vietnamese",
        native_name="Tiếng Việt",
        base="vi",
        flag="🇻🇳",
        provider_codes={
            STTProviderId.OPENAI: "vi",
            STTProviderId.AZURE: "vi-VN",
            TTSProviderId.ELEVENLABS: "vi",
            TTSProviderId.AZURE: "vi-VN",
        },
        preferred_stt=(STTProviderId.OPENAI, STTProviderId.AZURE),
        preferred_tts=(TTSProviderId.ELEVENLABS, TTSProviderId.AZURE),
    ),
    LanguageSpec(
        code="th-TH",
        name="Thai",
        native_name="ไทย",
        base="th",
        flag="🇹🇭",
        provider_codes={
            STTProviderId.OPENAI: "th",
            STTProviderId.AZURE: "th-TH",
            TTSProviderId.AZURE: "th-TH",
        },
        preferred_stt=(STTProviderId.AZURE, STTProviderId.OPENAI),
        preferred_tts=(TTSProviderId.AZURE,),
    ),
    LanguageSpec(
        code="ru-RU",
        name="Russian",
        native_name="Русский",
        base="ru",
        flag="🇷🇺",
        provider_codes={
            STTProviderId.DEEPGRAM: "ru",
            STTProviderId.OPENAI: "ru",
            TTSProviderId.ELEVENLABS: "ru",
        },
        preferred_stt=(STTProviderId.DEEPGRAM, STTProviderId.OPENAI),
        preferred_tts=(TTSProviderId.ELEVENLABS,),
    ),
)

BY_CODE: dict[str, LanguageSpec] = {spec.code: spec for spec in LANGUAGES}

#: Fallback used whenever an unknown locale is supplied.
DEFAULT_LANGUAGE = BY_CODE["en-US"]


def get(code: str | None) -> LanguageSpec:
    """Resolve a locale to a :class:`LanguageSpec`, tolerating loose input.

    Accepts ``zh-CN``, ``zh_CN``, ``ZH-cn`` and bare ``zh`` (which resolves to
    the first registered locale with that base). Unknown input falls back to
    :data:`DEFAULT_LANGUAGE` rather than raising - a bad locale must never take
    a live call down.
    """
    if not code:
        return DEFAULT_LANGUAGE

    normalised = code.replace("_", "-").strip()
    if not normalised:
        return DEFAULT_LANGUAGE

    parts = normalised.split("-")
    canonical = parts[0].lower()
    if len(parts) > 1:
        canonical = f"{canonical}-{parts[-1].upper()}"

    if canonical in BY_CODE:
        return BY_CODE[canonical]

    # Bare base language, e.g. "zh" -> first zh-* locale.
    base = parts[0].lower()
    for spec in LANGUAGES:
        if spec.base == base:
            return spec

    return DEFAULT_LANGUAGE


def resolve_many(codes: Iterable[str]) -> list[LanguageSpec]:
    """Resolve a list of locales, dropping duplicates but keeping order."""
    seen: set[str] = set()
    out: list[LanguageSpec] = []
    for code in codes:
        spec = get(code)
        if spec.code not in seen:
            seen.add(spec.code)
            out.append(spec)
    return out


def supported_by(provider: str, modality: str) -> list[LanguageSpec]:
    """Languages for which ``provider`` is a listed preference."""
    key = "preferred_stt" if modality == "stt" else "preferred_tts"
    return [spec for spec in LANGUAGES if provider in getattr(spec, key)]
