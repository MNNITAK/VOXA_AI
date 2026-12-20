"""Post-call analysis: summary, outcome, sentiment, extracted fields.

Runs once after the caller hangs up, so latency does not matter and a cheap
model is fine. Everything here is best-effort: a failed analysis produces a
call record with an empty summary, never a lost call record.
"""

from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime
from typing import Any

from core.config.enums import CallOutcome, CaptureType, Sentiment, Speaker
from core.config.schemas import AgentConfig, CaptureField
from core.providers.base import Message
from core.providers.chain import ProviderChainRuntime

logger = logging.getLogger(__name__)

_KEYS = frozenset({"summary", "outcome", "sentiment", "extracted", "follow_up", "lead"})
#: The model thinks first, and that counts: 500 can be gone before the answer begins.
MAX_TOKENS = 1_500

_PROMPT = """\
You are analysing a completed phone call between an AI agent and a caller.

The agent's objective was: {goal}

Transcript:
{transcript}

Return ONLY a JSON object with these keys:
  "summary": two or three sentences describing what happened and what was agreed.
  "outcome": one of {outcomes}
  "sentiment": one of {sentiments} — the caller's overall sentiment, not the agent's.
  "extracted": {extracted_spec}
  "follow_up": a short next action, or an empty string if none is needed.

Report only what the transcript supports. Do not infer or invent details.
If the caller did not give a value, omit that key rather than guessing."""

#: How ready the caller is to buy, 0 to 1 each. Leads are scored from these
#: (``control_plane.leads``); the model is never asked for a score.
LEAD_SIGNALS = {
    "intent": "wants what is offered",
    "timeline": "how soon they want it: 1 is now, 0 is no time in mind",
    "budget": "can and will pay for it",
    "authority": "decides it themselves",
    "urgency": "has a pressing need",
    "engagement": "took part in the conversation, asked questions",
    "sentiment": "how positive they were",
}
_LEAD_PROMPT = """

Add one more key:
  "lead": an object describing the caller as a possible customer:
{signals}
      "objections": a list of short phrases, one for each doubt the caller raised and kept.
      "not_interested": true only if the caller said in so many words that they do not want it.
      "booked": true only if a visit, appointment, demo or order was firmly agreed.
  Each number is from 0 to 1. Use null for what the conversation does not show."""

#: Used when the agent declares no capture schema. Unconstrained, and therefore
#: only good for display - the CRM cannot type or query what it gets back.
_FREEFORM_SPEC = (
    "an object of concrete facts the caller gave (name, email, address, dates,\n"
    "      times, order numbers, quantities...). Use an empty object if none."
)

_TYPE_HINTS: dict[str, str] = {
    CaptureType.STRING: "a short string",
    CaptureType.NUMBER: "a number, digits only",
    CaptureType.BOOLEAN: "true or false",
    CaptureType.DATE: "a date as YYYY-MM-DD",
    CaptureType.TIME: "a 24-hour time as HH:MM",
    CaptureType.DATETIME: "an ISO-8601 timestamp",
    CaptureType.EMAIL: "an email address",
    CaptureType.PHONE: "a phone number in E.164 format",
}


def _extraction_spec(fields: list[CaptureField]) -> str:
    """Describe the requested keys precisely enough to get them back typed."""
    if not fields:
        return _FREEFORM_SPEC

    lines = ["an object with exactly these keys, omitting any the caller did not give:"]
    for field in fields:
        if field.type == CaptureType.ENUM:
            hint = "one of " + ", ".join(f'"{o}"' for o in field.options)
        else:
            hint = _TYPE_HINTS.get(field.type, "a short string")
        detail = f" — {field.description}" if field.description else ""
        lines.append(f'      "{field.name}": {hint}{detail}')
    return "\n".join(lines)


def transcript_text(transcript: list[dict[str, Any]]) -> str:
    """A stored transcript as the flat text the model reads.

    The same layout as ``ConversationContext.transcript_text``, from the
    serialised entries on the call record.
    """
    lines = []
    for entry in transcript:
        speaker, text = entry.get("speaker"), str(entry.get("text") or "")
        if speaker == Speaker.TOOL or not text:
            continue
        label = "Agent" if speaker == Speaker.AGENT else "Caller"
        suffix = " [interrupted]" if entry.get("interrupted") else ""
        lines.append(f"{label}: {text}{suffix}")
    return "\n".join(lines)


def analysis_request(
    config: AgentConfig, transcript: str, *, max_tokens: int = MAX_TOKENS, lead: bool = False
) -> tuple[list[dict[str, Any]], int]:
    """``(messages, max_tokens)`` for analysing one call. ``lead``: ask for lead signals too."""
    fields = list(config.capture_fields)
    prompt = _PROMPT.format(
        goal=config.goal or "General conversation.",
        transcript=transcript[-12_000:],  # long calls: the tail matters most
        outcomes=", ".join(f'"{o.value}"' for o in CallOutcome),
        sentiments=", ".join(f'"{s.value}"' for s in Sentiment),
        extracted_spec=_extraction_spec(fields),
    )
    if lead:
        prompt += _LEAD_PROMPT.format(
            signals="\n".join(f'      "{name}": {hint}' for name, hint in LEAD_SIGNALS.items())
        )

    # A schema needs room to come back. Two calls with the same agent returning
    # different subsets because one hit the token ceiling is exactly the kind
    # of silent inconsistency this feature exists to remove.
    budget = max(max_tokens, 300 + 60 * len(fields)) + (200 if lead else 0)
    return [
        {"role": "system", "content": "You output only valid JSON."},
        {"role": "user", "content": prompt},
    ], budget


async def analyse_call(
    llm_chain: ProviderChainRuntime[Any],
    config: AgentConfig,
    transcript: str,
    *,
    max_tokens: int = MAX_TOKENS,
) -> dict[str, Any]:
    """Summarise and classify a finished call on a given provider chain.

    The control plane does this in its ``call.analyze`` job instead, through
    the metered client.
    """
    if not transcript.strip():
        return _empty("no conversation took place")
    messages, budget = analysis_request(config, transcript, max_tokens=max_tokens)

    try:
        result = await llm_chain.execute(
            lambda provider, link: provider.generate(
                [Message(**message) for message in messages],
                temperature=0.0,
                max_tokens=budget,
            ),
            budget_ms=30_000,
        )
    except Exception as exc:  # noqa: BLE001
        logger.warning("post-call analysis failed: %s", exc)
        return _empty(f"analysis unavailable: {exc}")

    return parse_analysis(result.value.text, list(config.capture_fields))


def _json_object(text: str) -> dict[str, Any] | None:
    """The object with most of our keys. There may be braces in the text around it."""
    decoder, best, at = json.JSONDecoder(strict=False), None, text.find("{")
    while at >= 0:
        try:
            found, end = decoder.raw_decode(text, at)
        except json.JSONDecodeError:
            end = at + 1
        else:
            if len(_KEYS & found.keys()) > len(_KEYS & (best or {}).keys()):
                best = found
        at = text.find("{", end)
    return best


def parse_analysis(raw: str, fields: list[CaptureField] | None = None) -> dict[str, Any]:
    """Extract the JSON object, tolerating markdown fences and preamble."""
    parsed = _json_object(raw or "")
    if parsed is None:
        logger.warning("analysis returned no JSON object")  # no words of the call here
        return _empty("could not parse analysis output")

    raw_extracted = parsed.get("extracted")
    raw_extracted = raw_extracted if isinstance(raw_extracted, dict) else {}

    result = {
        "summary": str(parsed.get("summary", "")).strip(),
        "outcome": _coerce(parsed.get("outcome"), CallOutcome, CallOutcome.UNKNOWN),
        "sentiment": _coerce(parsed.get("sentiment"), Sentiment, Sentiment.NEUTRAL),
        "extracted": coerce_captures(raw_extracted, fields or []),
        "follow_up": str(parsed.get("follow_up", "")).strip(),
    }
    if isinstance(parsed.get("lead"), dict):
        result["lead"] = parse_lead(parsed["lead"])
    return result


def parse_lead(raw: dict[str, Any]) -> dict[str, Any]:
    """Lead signals with whatever is not usable left out, which counts as unknown."""
    signals: dict[str, Any] = {}
    for name in LEAD_SIGNALS:
        value = raw.get(name)
        if isinstance(value, int | float) and not isinstance(value, bool) and 0 <= value <= 1:
            signals[name] = float(value)
    objections = raw.get("objections")
    if isinstance(objections, list):
        texts = [" ".join(o.split())[:120] for o in objections if isinstance(o, str)]
        signals["objections"] = [t for t in dict.fromkeys(texts) if t][:10]
    for name in ("not_interested", "booked"):
        signals[name] = raw.get(name) is True
    return signals


def coerce_captures(raw: dict[str, Any], fields: list[CaptureField]) -> dict[str, Any]:
    """Type and filter extracted values against the agent's capture schema.

    With no schema this is a pass-through, preserving the old behaviour for
    agents that have not declared one. With a schema, unknown keys are dropped
    and values that cannot be coerced are discarded rather than stored wrong -
    a blank field in the CRM is recoverable, a plausible-looking wrong one is
    not.
    """
    if not fields:
        return raw

    by_name = {f.name: f for f in fields}
    out: dict[str, Any] = {}

    for key, value in raw.items():
        field = by_name.get(key)
        if field is None:
            logger.debug("dropping unrequested capture key %r", key)
            continue
        coerced = _coerce_value(value, field)
        if coerced is not None:
            out[key] = coerced

    missing = [f.name for f in fields if f.required and f.name not in out]
    if missing:
        logger.info("call did not capture required fields: %s", ", ".join(missing))
    return out


def _coerce_value(value: Any, field: CaptureField) -> Any | None:
    """Convert one extracted value to its declared type, or None if it will not."""
    if value in (None, "", [], {}):
        return None

    try:
        match field.type:
            case CaptureType.NUMBER:
                if isinstance(value, bool):
                    return None
                if isinstance(value, (int, float)):
                    return value
                digits = re.sub(r"[^\d.\-]", "", str(value))
                return float(digits) if "." in digits else int(digits)

            case CaptureType.BOOLEAN:
                if isinstance(value, bool):
                    return value
                return str(value).strip().lower() in {"true", "yes", "y", "1"}

            case CaptureType.DATE:
                return date.fromisoformat(str(value).strip()[:10]).isoformat()

            case CaptureType.DATETIME:
                return datetime.fromisoformat(str(value).strip()).isoformat()

            case CaptureType.TIME:
                text = str(value).strip()
                if not re.fullmatch(r"[0-2]?\d:[0-5]\d", text):
                    return None
                hour, minute = text.split(":")
                return f"{int(hour):02d}:{minute}"

            case CaptureType.EMAIL:
                text = str(value).strip()
                return text if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", text) else None

            case CaptureType.ENUM:
                text = str(value).strip()
                lowered = {o.lower(): o for o in field.options}
                return lowered.get(text.lower())

            case _:
                return str(value).strip()[:500]
    except (ValueError, TypeError):
        logger.debug("could not coerce %r to %s for field %s", value, field.type, field.name)
        return None


def _coerce(value: Any, enum_cls: type, default: Any) -> str:
    """Map a model's free-text label onto our enum, falling back safely."""
    if not value:
        return str(default)
    candidate = str(value).strip().lower().replace(" ", "_").replace("-", "_")
    for member in enum_cls:
        if member.value == candidate:
            return member.value
    logger.debug("unrecognised %s value %r", enum_cls.__name__, value)
    return str(default)


def _empty(reason: str) -> dict[str, Any]:
    return {
        "summary": "",
        "outcome": str(CallOutcome.UNKNOWN),
        "sentiment": str(Sentiment.NEUTRAL),
        "extracted": {},
        "follow_up": "",
        "note": reason,
    }
