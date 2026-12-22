"""Configuration contract shared by the dashboard, control plane and engine.

Everything a non-technical operator can tune lives here. The dashboard renders
forms against these models, the control plane persists them, and the voice
engine consumes them - one definition, no drift.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from core.config import languages
from core.config.enums import (
    AgentRole,
    CaptureType,
    LLMProviderId,
    Personality,
    ResponseLength,
    SpeakingStyle,
    STTProviderId,
    TranslationMode,
    TTSProviderId,
)

logger = logging.getLogger(__name__)


class _Base(BaseModel):
    model_config = ConfigDict(extra="forbid", use_enum_values=True, validate_assignment=True)


def coerce_variables(values: Any) -> Any:
    """Stringify prompt-variable values; drop ``None``.

    Variables are substituted into prompt text, so they are strings - but they
    are fed from JSON sources (captured contact fields, API payloads) that hold
    ints, floats and booleans. Booleans render as JSON does (``true``) and
    containers as JSON, so the model sees the value the operator saw.
    Anything that is not a mapping is passed through for pydantic to reject.
    """
    if not isinstance(values, dict):
        return values
    out: dict[str, str] = {}
    for key, value in values.items():
        if value is None:
            continue
        if isinstance(value, bool):
            out[str(key)] = "true" if value else "false"
        elif isinstance(value, (dict, list, tuple)):
            out[str(key)] = json.dumps(value, ensure_ascii=False, default=str)
        else:
            out[str(key)] = str(value)
    return out


def merge_variables(*sources: Any) -> dict[str, str]:
    """Merge prompt-variable sources, later ones winning.

    Each source is coerced on its own *before* merging: a ``None`` in a later
    source does not erase an earlier value, and a source that is not a mapping
    (a malformed contact record) is skipped instead of failing the call.
    """
    merged: dict[str, str] = {}
    for source in sources:
        if not source:
            continue
        coerced = coerce_variables(source)
        if not isinstance(coerced, dict):
            logger.warning("ignoring prompt variables of type %s", type(source).__name__)
            continue
        merged.update(coerced)
    return merged


# --------------------------------------------------------------------------- #
#  Provider chains
# --------------------------------------------------------------------------- #


class ProviderLink(_Base):
    """One rung in a failover ladder."""

    provider: str
    #: Provider-specific model id. ``None`` means "use the provider default".
    model: str | None = None
    #: Hard ceiling for this link. Exceeding it counts as a failure and the
    #: chain advances. Kept low for STT/TTS because voice is latency-critical.
    timeout_ms: int = Field(default=8_000, ge=250, le=120_000)
    #: Retries *within* this link before advancing to the next one.
    max_retries: int = Field(default=1, ge=0, le=5)
    #: Free-form provider options (voice ids, endpointing, sample rates...).
    options: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True

    @field_validator("provider")
    @classmethod
    def _lower(cls, v: str) -> str:
        return v.strip().lower()


class ProviderChain(_Base):
    """An ordered primary → fallback₁ → fallback₂ ladder for one modality.

    The engine walks the chain top-down, skipping links whose circuit breaker is
    open. See ``core.providers.chain`` for the runtime behaviour.
    """

    links: list[ProviderLink] = Field(min_length=1)
    #: Seconds a link stays benched after tripping its breaker.
    breaker_cooldown_s: float = Field(default=30.0, ge=1.0, le=600.0)
    #: Consecutive failures that trip the breaker.
    breaker_threshold: int = Field(default=3, ge=1, le=20)
    #: After a successful failover, keep using the fallback until the call ends
    #: rather than probing the primary again mid-conversation. Re-probing costs
    #: a turn of latency if the primary is still down.
    sticky_failover: bool = True

    @property
    def primary(self) -> ProviderLink:
        return self.links[0]

    def enabled_links(self) -> list[ProviderLink]:
        return [link for link in self.links if link.enabled]

    @model_validator(mode="after")
    def _at_least_one_enabled(self) -> "ProviderChain":
        if not self.enabled_links():
            raise ValueError("provider chain must have at least one enabled link")
        return self

    @classmethod
    def single(cls, provider: str, model: str | None = None, **options: Any) -> "ProviderChain":
        """Convenience for a chain with no fallbacks."""
        return cls(links=[ProviderLink(provider=provider, model=model, options=options)])


# --------------------------------------------------------------------------- #
#  Language
# --------------------------------------------------------------------------- #


class LanguageConfig(_Base):
    """Multilingual behaviour for a conversation."""

    #: Locale the caller is expected to speak. Drives STT language selection.
    input_language: str = "en-US"
    #: Locale the agent replies in. Drives TTS voice/locale selection.
    output_language: str = "en-US"
    #: Let STT identify the spoken language instead of pinning ``input_language``.
    auto_detect: bool = False
    #: Locales auto-detection is allowed to choose between. Empty means "any the
    #: provider supports"; constraining it materially improves accuracy.
    detect_candidates: list[str] = Field(default_factory=list)
    translation_mode: TranslationMode = TranslationMode.MIRROR_CALLER
    #: Voice accent hint, e.g. ``british``, ``neutral``. Provider-dependent.
    accent: str | None = None
    #: Formatting locale for dates/currency spoken by the agent.
    locale: str | None = None
    #: Re-select STT/TTS mid-call when the detected language changes. Costs one
    #: provider reconnect but is what makes true code-switching work.
    switch_providers_on_detect: bool = True

    @field_validator("input_language", "output_language")
    @classmethod
    def _known_locale(cls, v: str) -> str:
        return languages.get(v).code

    @field_validator("output_language")
    @classmethod
    def _speakable(cls, v: str) -> str:
        # An agent cannot be set to *speak* a language there is no voice for;
        # it speaks the registered substitute (Hindi for Assamese, etc.).
        return languages.spoken_language(v)

    @field_validator("detect_candidates")
    @classmethod
    def _known_candidates(cls, v: list[str]) -> list[str]:
        return [spec.code for spec in languages.resolve_many(v)]

    @model_validator(mode="after")
    def _default_locale(self) -> "LanguageConfig":
        if self.locale is None:
            object.__setattr__(self, "locale", self.output_language)
        return self

    @property
    def input_spec(self) -> languages.LanguageSpec:
        return languages.get(self.input_language)

    @property
    def output_spec(self) -> languages.LanguageSpec:
        return languages.get(self.output_language)

    @classmethod
    def indian(cls, default: str = "en-IN") -> "LanguageConfig":
        """Open in ``default``, then follow the caller into any Indian language."""
        return cls(
            input_language=default,
            output_language=default,
            auto_detect=True,
            detect_candidates=list(languages.INDIAN_LANGUAGE_CODES),
            translation_mode=TranslationMode.MIRROR_CALLER,
        )


# --------------------------------------------------------------------------- #
#  Voice
# --------------------------------------------------------------------------- #


class VoiceConfig(_Base):
    """Synthesis parameters.

    Fields are normalised 0..1 where providers disagree on scale; each TTS
    adapter maps them onto its own API (see ``core/providers/tts/*``). That
    keeps the dashboard sliders meaningful across vendors.
    """

    #: Provider-specific voice id, e.g. an ElevenLabs voice uuid or ``alloy``.
    voice_id: str | None = None
    #: Human label shown in the dashboard.
    voice_name: str | None = None
    speed: float = Field(default=1.0, ge=0.25, le=4.0)
    stability: float = Field(default=0.5, ge=0.0, le=1.0)
    similarity: float = Field(default=0.75, ge=0.0, le=1.0)
    expressiveness: float = Field(default=0.5, ge=0.0, le=1.0)
    #: Sampling temperature for models that support voice-level variation.
    temperature: float = Field(default=0.6, ge=0.0, le=2.0)
    #: Stream audio as it is generated. Off means wait for the full clip -
    #: dramatically worse perceived latency, but useful when debugging.
    streaming: bool = True
    #: Output sample rate handed to the media transport.
    sample_rate: int = Field(default=24_000, ge=8_000, le=48_000)


# --------------------------------------------------------------------------- #
#  Turn taking / barge-in
# --------------------------------------------------------------------------- #


class BargeInConfig(_Base):
    """When and how the caller may interrupt the agent."""

    enabled: bool = True
    #: 0 = only interrupt on very loud, sustained speech; 1 = hair trigger.
    #: Mapped onto VAD threshold + required speech duration in ``turn.py``.
    sensitivity: float = Field(default=0.5, ge=0.0, le=1.0)
    #: Sustained speech required before we treat it as a real interruption.
    #: Guards against coughs, "mm-hm" backchannels and line noise.
    min_speech_ms: int = Field(default=240, ge=40, le=2_000)
    #: Words below this count are ignored as backchannel ("yeah", "okay").
    min_words: int = Field(default=1, ge=0, le=10)
    #: Require transcribed words before interrupting, never energy alone.
    #:
    #: A PSTN leg has no acoustic echo cancellation, and the echo lasts for as
    #: long as the agent is speaking - so an energy-only trigger fires
    #: throughout, not just at the start. ``echo_guard_ms`` alone was not
    #: enough: a live call still self-interrupted at played_ms=710.
    #:
    #: The cost is the ~200-400 ms STT needs to produce a first word, which is
    #: a far better trade than an agent that talks over itself. Turn this off
    #: only on a leg with real echo cancellation, such as a browser call.
    require_transcript: bool = True
    #: Grace period after the agent's audio starts, during which VAD alone may
    #: not interrupt.
    #:
    #: A PSTN leg has no acoustic echo cancellation, so the agent's own voice
    #: arrives back on the caller's track: loud, sustained and well above the
    #: noise floor - indistinguishable from a real interruption to energy VAD.
    #: On a live inbound call this truncated every greeting at ~200 ms and the
    #: caller heard nothing at all. Within this window an interruption must be
    #: corroborated by a transcript that is not the agent's own words.
    echo_guard_ms: int = Field(default=700, ge=0, le=5_000)
    #: Discard caller transcripts that are the agent's own voice coming back.
    #:
    #: This is the single biggest difference between a browser call and a phone
    #: call. A browser runs acoustic echo cancellation, so the agent's voice
    #: never reaches the microphone stream. A PSTN leg has none: the agent
    #: hears itself, STT transcribes it as if the caller had spoken, and the
    #: turn detector accumulates it into a turn. That turn then commits and the
    #: model is asked to reply to the agent's *own previous sentence* - which is
    #: heard as the agent answering the question before the one just asked.
    #:
    #: `echo_guard_ms` and `require_transcript` only ever governed whether echo
    #: could *interrupt*. Neither stopped it becoming a turn.
    #:
    #: Safe to leave on for a browser leg: it only applies while the agent is
    #: audible, and only to text that substantially repeats the agent's own
    #: words, so a caller answering normally is never affected.
    suppress_echo_transcripts: bool = True
    #: Phrases that never count as an interruption, per language.
    backchannel_phrases: list[str] = Field(
        default_factory=lambda: [
            "yeah", "yes", "ok", "okay", "mm", "mhm", "uh huh", "right", "sure",
            "嗯", "对", "好", "है", "हाँ", "sí", "oui", "ja", "نعم",
            # Indian languages: how callers say "mm-hm" while the agent talks,
            # romanised (as code-mixed STT often writes them) and native.
            "haan", "ha", "haan ji", "haanji", "ji", "hmm", "hm", "achha", "accha",
            "acha", "theek hai", "thik hai", "ok ji",
            "हां", "हाँ जी", "जी", "अच्छा", "ठीक है", "हम्म",
            "aamaa", "sari", "சரி", "ஆமா", "ம்",
            "avunu", "sare", "అవును", "సరే",
            "হ্যাঁ", "আচ্ছা", "ঠিক আছে",
            "ho", "बरं", "हो",
            "houdu", "ಹೌದು", "ಸರಿ",
            "athe", "sheri", "അതെ", "ശരി",
            "haa", "હા", "સારું",
            # Other spellings of the same sounds, as STT writes them.
            "yep", "yup", "mm hmm", "mhmm", "alright", "bilkul", "बिल्कुल", "बिलकुल",
            "theek", "thik", "thik ache", "han", "haan jee",
            "ठीक", "हां जी", "हाँजी", "हांजी", "हूँ", "हूं", "ठीक आहे",
            "aama", "aamaam", "aamam", "seri", "ஆமாம்", "ஆம்", "ம்ம்", "சரிங்க",
            "avunandi", "అవునండి", "ఆ", "howdu", "ಹೌದ್ರಿ", "athey", "ആ", "ഉം",
            "hyan", "accha thik ache", "ঠিক", "barabar", "બરાબર", "ਠੀਕ", "ਅੱਛਾ",
            "ਹਾਂ", "ਹਾਂ ਜੀ", "ਠੀਕ ਹੈ",
        ]
    )
    #: Stop audio playback the instant an interruption is confirmed.
    stop_playback: bool = True
    #: Keep the truncated agent turn in history, marked as interrupted, so the
    #: model knows the caller only heard part of what it said.
    keep_interrupted_text: bool = True


class TurnDetectionConfig(_Base):
    """Endpointing - deciding the caller has finished speaking."""

    #: Silence after speech before the turn is closed.
    silence_ms: int = Field(default=700, ge=100, le=5_000)
    #: Longer window used when the caller trails off mid-sentence (no terminal
    #: punctuation from STT). Avoids cutting people off mid-thought.
    incomplete_sentence_silence_ms: int = Field(default=1_100, ge=100, le=6_000)
    #: Hard cap on a single caller turn.
    max_turn_ms: int = Field(default=30_000, ge=2_000, le=120_000)
    #: Nothing at all from the caller for this long → agent re-engages.
    silence_timeout_ms: int = Field(default=10_000, ge=1_000, le=120_000)
    #: How many times to nudge a silent caller before hanging up.
    max_silence_prompts: int = Field(default=2, ge=0, le=5)
    #: What the agent says when it re-engages, cycled in order.
    silence_prompts: list[str] = Field(
        default_factory=lambda: ["Are you still there?", "Hello? Can you hear me?"]
    )
    #: Wait this long after the caller stops before the agent speaks. A small
    #: pause reads as natural; zero reads as robotic interruption.
    response_delay_ms: int = Field(default=120, ge=0, le=2_000)
    #: Silence still required after the STT provider reports end-of-utterance.
    #:
    #: A provider endpoint is evidence, not a verdict. Deepgram declares an
    #: utterance over after 300 ms of trailing silence, which is tuned for
    #: transcription rather than conversation - measured on real calls it
    #: decided 72% of turns and split single sentences across two of them.
    #: Keeping a floor here means the endpoint *shortens* the wait instead of
    #: removing it, so short complete answers stay fast while the caller who
    #: pauses mid-thought is still protected by
    #: :attr:`incomplete_sentence_silence_ms`.
    provider_endpoint_silence_ms: int = Field(default=250, ge=0, le=2_000)
    #: Window for an utterance that ends in digits, whatever its punctuation.
    #:
    #: Callers read phone numbers, card numbers and times out in groups, with a
    #: pause between each. STT runs with ``smart_format``, so those arrive as
    #: digits - and often with a full stop after a group, which every other rule
    #: here reads as "finished". Vapi carries the same rule as
    #: ``onNumberSeconds`` (0.5s) and applies it ahead of its punctuation test;
    #: so do we.
    number_silence_ms: int = Field(default=500, ge=0, le=3_000)


# --------------------------------------------------------------------------- #
#  Tools
# --------------------------------------------------------------------------- #


class ToolParameter(_Base):
    name: str
    type: Literal["string", "number", "integer", "boolean"] = "string"
    description: str = ""
    required: bool = True
    enum: list[str] | None = None


def _without_lengths(schema: Any) -> Any:
    """``schema`` as the model gets it. Whoever runs the tool checks the lengths;
    here they only cost tokens, on every turn of the call."""
    if isinstance(schema, dict):
        return {
            key: _without_lengths(value) for key, value in schema.items()
            if not (key in ("minLength", "maxLength") and isinstance(value, int))
        }
    return [_without_lengths(item) for item in schema] if isinstance(schema, list) else schema


class ToolConfig(_Base):
    """A function the agent may call mid-conversation."""

    name: str
    description: str
    parameters: list[ToolParameter] = Field(default_factory=list)
    #: ``builtin`` dispatches to ``core.engine.tools``; ``webhook`` POSTs to ``url``;
    #: ``connector`` goes through the control plane's executor (ARCHITECTURE §7.2).
    kind: Literal["builtin", "webhook", "connector"] = "builtin"
    url: str | None = None
    headers: dict[str, str] = Field(default_factory=dict)
    timeout_ms: int = Field(default=6_000, ge=250, le=30_000)
    #: Spoken while the tool runs so the line does not go dead.
    filler_phrase: str | None = "One moment while I check that."
    enabled: bool = True
    #: Full JSON Schema of the arguments; takes precedence over ``parameters``,
    #: which is flat and cannot express arrays or nested objects. Omitted from
    #: dumps when unset, so a worker that predates the field still accepts them.
    json_schema: dict[str, Any] | None = Field(default=None, exclude_if=lambda v: v is None)
    #: Catalog name of the connector tool this runs (``calendar.create_event``).
    #: Unset means ``name``. Omitted from dumps when unset, as above.
    connector_tool: str | None = Field(default=None, exclude_if=lambda v: v is None)

    @field_validator("json_schema")
    @classmethod
    def _schema_is_an_object(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        if v is not None and v.get("type") != "object":
            raise ValueError("a tool's json_schema must have type 'object'")
        return v

    @model_validator(mode="after")
    def _kind_matches_target(self) -> "ToolConfig":
        if self.kind == "webhook" and not self.url:
            raise ValueError(f"tool '{self.name}' is a webhook but has no url")
        if self.connector_tool and self.kind != "connector":
            raise ValueError(f"tool '{self.name}' names a connector tool but is a {self.kind}")
        return self

    @property
    def connector_target(self) -> str:
        """The connector tool to execute, as the connector catalog spells it."""
        return self.connector_tool or self.name

    def to_json_schema(self, *, llm_name: str | None = None) -> dict[str, Any]:
        """Render as an OpenAI/Anthropic-style function schema.

        ``llm_name`` replaces ``name`` when that is not a valid function name
        for the providers (see :class:`core.config.tool_names.ToolNameMap`).
        """
        if self.json_schema is not None:
            return {
                "name": llm_name or self.name,
                "description": self.description,
                "parameters": {"properties": {}, **_without_lengths(self.json_schema)},
            }

        props: dict[str, Any] = {}
        required: list[str] = []
        for p in self.parameters:
            spec: dict[str, Any] = {"type": p.type, "description": p.description}
            if p.enum:
                spec["enum"] = p.enum
            props[p.name] = spec
            if p.required:
                required.append(p.name)
        return {
            "name": llm_name or self.name,
            "description": self.description,
            "parameters": {"type": "object", "properties": props, "required": required},
        }


class CaptureField(_Base):
    """One thing the agent should learn about the caller.

    This is the CRM's schema, declared on the agent. A dental agent captures
    ``patient_name``, ``reason_for_visit``, ``insurance_provider``; a broker
    captures ``budget`` and ``area``. Post-call analysis is asked for exactly
    these keys, the result is coerced to these types, and the values land on
    the contact - so the CRM's columns are a consequence of the agent's job
    rather than something the operator configures separately.

    Without this the extraction is unconstrained and two calls to the same
    agent produce ``{"email": ...}`` and ``{"e-mail": ...}``, which is why the
    captured data was previously unusable for anything but display.
    """

    #: Machine key. Becomes the column on the contact.
    name: str = Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")
    #: Shown in the CRM. Defaults to a title-cased ``name``.
    label: str = ""
    type: CaptureType = CaptureType.STRING
    #: Told to the analysis model verbatim, so phrase it as an instruction.
    description: str = ""
    #: Options for ``enum`` fields; ignored otherwise.
    options: list[str] = Field(default_factory=list)
    #: Flagged in the UI when missing, so gaps are visible. Never blocks a call.
    required: bool = False
    #: Promote to a first-class contact attribute rather than a custom field.
    #: Only ``name``, ``email`` and ``company`` are promotable.
    maps_to: Literal["name", "email", "company", ""] = ""

    @model_validator(mode="after")
    def _defaults(self) -> "CaptureField":
        if not self.label:
            object.__setattr__(self, "label", self.name.replace("_", " ").title())
        if self.type is CaptureType.ENUM and not self.options:
            raise ValueError(f"capture field '{self.name}' is an enum but has no options")
        return self


# --------------------------------------------------------------------------- #
#  Agent
# --------------------------------------------------------------------------- #

#: Token ceilings and prompt directives per response-length setting.
RESPONSE_LENGTH_HINTS: dict[str, tuple[int, str]] = {
    ResponseLength.TERSE: (60, "Reply in at most one short sentence."),
    ResponseLength.SHORT: (120, "Reply in one or two short sentences."),
    ResponseLength.MEDIUM: (240, "Reply in two to four sentences."),
    ResponseLength.DETAILED: (500, "Give a thorough answer, but stay conversational."),
}


def indian_stt_chain() -> ProviderChain:
    """Sarvam Saaras (all Indian languages) with Deepgram Nova-3 behind it."""
    return ProviderChain(
        links=[
            ProviderLink(provider=STTProviderId.SARVAM, model="saaras:v4", timeout_ms=5_000),
            ProviderLink(provider=STTProviderId.DEEPGRAM, model="nova-3", timeout_ms=5_000),
        ]
    )


def with_stt_backup(config: AgentConfig) -> AgentConfig:
    """``config`` with Deepgram behind its only STT provider.

    Agents saved without a backup get one this way as soon as the platform has a
    Deepgram key; without one the link is ignored (``registry.build_chain``). A
    chain that already mentions Deepgram, even switched off, is left alone, and
    so is a language it does not hear.
    """
    backup = indian_stt_chain().links[-1]
    if len({link.provider for link in config.stt.enabled_links()}) != 1:
        return config
    if any(link.provider == backup.provider for link in config.stt.links):
        return config
    if backup.provider not in languages.get(config.language.input_language).provider_codes:
        return config
    stt = config.stt.model_copy(update={"links": [*config.stt.links, backup]})
    return config.model_copy(update={"stt": stt})


def default_llm_chain() -> ProviderChain:
    """GPT-5.4 mini on Azure, Groq's Qwen 3.8 behind it.

    GPT-5.4 mini called every tool right in ``bench/llm_compare.py`` and never
    made up a detail; Qwen is quicker but on Groq's free plan runs out of tokens
    within a few calls. Reasoning stays off: on a call every token of hidden
    thinking is silence the caller sits through (Azure sends "none" by default).
    """
    return ProviderChain(
        links=[
            ProviderLink(provider=LLMProviderId.AZURE, model="gpt-5.4-mini", timeout_ms=3_500),
            ProviderLink(
                provider=LLMProviderId.GROQ,
                model="qwen/qwen3.8-27b",
                timeout_ms=3_500,
                options={"extra_body": {"reasoning_effort": "none"}},
            ),
        ]
    )


def indian_tts_chain() -> ProviderChain:
    """Sarvam Bulbul only - the one voice that covers the Indian languages."""
    return ProviderChain(
        links=[
            ProviderLink(provider=TTSProviderId.SARVAM, model="bulbul:v4-flash", timeout_ms=6_000),
        ]
    )


class CallerActionsConfig(_Base):
    """Limits on what an agent may do for callers (ARCHITECTURE §11.2, B7).

    Which tools it may use at all is ``AgentConfig.third_party_tools``.
    """

    #: Days on which appointments may be booked: 0 is Monday.
    booking_days: list[int] = Field(default_factory=lambda: [0, 1, 2, 3, 4, 5], min_length=1, max_length=7)
    #: In the workspace's time zone.
    booking_opens: str = Field(default="10:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    booking_closes: str = Field(default="18:00", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    booking_minutes: int = Field(default=30, ge=10, le=240)
    #: Appointments this agent may book in a day, for all callers together.
    bookings_per_day: int = Field(default=20, ge=1, le=200)
    #: What a payment link says it is for. Callers have no say in it. Empty: a plain sentence.
    payment_description: str = Field(default="", max_length=100)
    #: The most one payment link may ask for. None: callers get no payment links.
    payment_limit_rupees: int | None = Field(default=None, ge=1, le=100_000)

    @field_validator("booking_days")
    @classmethod
    def _weekdays(cls, value: list[int]) -> list[int]:
        if not set(value) <= set(range(7)):
            raise ValueError("days are numbered 0 (Monday) to 6 (Sunday)")
        return sorted(set(value))

    @model_validator(mode="after")
    def _open_long_enough(self) -> CallerActionsConfig:
        opens, closes = (int(t[:2]) * 60 + int(t[3:]) for t in (self.booking_opens, self.booking_closes))
        if closes - opens < self.booking_minutes:
            raise ValueError("the closing time must leave room for at least one appointment after the opening time")
        return self


class AgentConfig(_Base):
    """Everything that defines an agent's behaviour on a call."""

    name: str = Field(min_length=1, max_length=120)
    description: str = ""

    # -- persona -----------------------------------------------------------
    system_prompt: str = ""
    role: AgentRole = AgentRole.RECEPTIONIST
    personality: Personality = Personality.PROFESSIONAL
    goal: str = ""
    conversation_instructions: str = ""
    speaking_style: SpeakingStyle = SpeakingStyle.NATURAL
    response_length: ResponseLength = ResponseLength.SHORT

    # -- greetings ---------------------------------------------------------
    #: Spoken verbatim on answer. If empty, the LLM improvises from the prompt.
    first_message: str = ""
    #: When true the agent waits for the caller to speak first.
    wait_for_greeting: bool = False
    voicemail_message: str = ""
    end_call_message: str = ""

    # -- generation --------------------------------------------------------
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    max_tokens: int = Field(default=250, ge=16, le=4_096)

    # -- sub-configs -------------------------------------------------------
    language: LanguageConfig = Field(default_factory=lambda: LanguageConfig.indian())
    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    barge_in: BargeInConfig = Field(default_factory=BargeInConfig)
    turn_detection: TurnDetectionConfig = Field(default_factory=TurnDetectionConfig)

    # -- provider ladders --------------------------------------------------
    #: Sarvam hears all 22 Indian languages; Deepgram covers the largest of
    #: them if Sarvam is down. Sarvam is the only voice - no TTS fallback.
    stt: ProviderChain = Field(default_factory=lambda: indian_stt_chain())
    tts: ProviderChain = Field(default_factory=lambda: indian_tts_chain())
    #: Voice is latency-bound: the caller hears every millisecond before the
    #: first word. These defaults favour fast models; operators who want a more
    #: capable model can change it in the dashboard without touching code.
    llm: ProviderChain = Field(default_factory=lambda: default_llm_chain())

    # -- CRM ---------------------------------------------------------------
    #: What this agent should learn about the caller. Defines the shape of the
    #: contact record, so the CRM is built by choosing the agent, not by
    #: configuring fields separately.
    capture_fields: list[CaptureField] = Field(default_factory=list)

    # -- tools & limits ----------------------------------------------------
    tools: list[ToolConfig] = Field(default_factory=list)
    #: Connector tools this agent may use while talking to somebody other than
    #: the account's owner, for tools that need that permission
    #: (``appointment.book``). Empty: none of them.
    third_party_tools: list[str] = Field(default_factory=list, max_length=50)
    caller_actions: CallerActionsConfig = Field(default_factory=CallerActionsConfig)
    max_call_duration_s: int = Field(default=600, ge=30, le=7_200)
    #: Number dialled by the ``transfer_call`` tool when none is specified.
    transfer_number: str | None = None
    record_call: bool = True
    #: Template variables substituted into prompts, e.g. ``{{customer_name}}``.
    variables: dict[str, str] = Field(default_factory=dict)

    @field_validator("variables", mode="before")
    @classmethod
    def _stringify_variables(cls, value: Any) -> Any:
        return coerce_variables(value)

    @property
    def effective_max_tokens(self) -> int:
        """``max_tokens`` clamped by the response-length setting."""
        ceiling, _ = RESPONSE_LENGTH_HINTS.get(self.response_length, (self.max_tokens, ""))
        return min(self.max_tokens, ceiling)


class RuntimeOverrides(_Base):
    """Per-call tweaks layered over the stored agent config.

    Used by the call launcher so an operator can, say, run one campaign in
    Mandarin without cloning the agent.
    """

    system_prompt_append: str | None = None
    first_message: str | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_tokens: int | None = Field(default=None, ge=16, le=4_096)
    input_language: str | None = None
    output_language: str | None = None
    voice_id: str | None = None
    variables: dict[str, str] = Field(default_factory=dict)

    @field_validator("variables", mode="before")
    @classmethod
    def _stringify_variables(cls, value: Any) -> Any:
        return coerce_variables(value)

    def apply(self, cfg: AgentConfig) -> AgentConfig:
        """Return a new config with overrides applied. Never mutates ``cfg``."""
        merged = cfg.model_copy(deep=True)
        if self.system_prompt_append:
            merged.system_prompt = f"{merged.system_prompt}\n\n{self.system_prompt_append}".strip()
        if self.first_message is not None:
            merged.first_message = self.first_message
        if self.temperature is not None:
            merged.temperature = self.temperature
        if self.max_tokens is not None:
            merged.max_tokens = self.max_tokens
        if self.input_language:
            merged.language.input_language = self.input_language
        if self.output_language:
            merged.language.output_language = self.output_language
        if self.voice_id:
            merged.voice.voice_id = self.voice_id
        if self.variables:
            merged.variables = {**merged.variables, **self.variables}
        return merged
