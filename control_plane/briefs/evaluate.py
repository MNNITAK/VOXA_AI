"""Did a call do what its brief asked? (ARCHITECTURE §4.5)

Pure functions. The model reads the transcript once, in ``call.analyze``;
:func:`analysis_config` makes that one reading look for what the brief wants. What
it answers is then checked by fixed rules, which have the last word.
"""

from __future__ import annotations

import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

from pydantic import ValidationError

from control_plane.briefs.presets import AGREE_PRICE
from control_plane.db.models import Call, CallBrief
from core.briefs.contract import BriefCreate, BriefResult, PriceLimits
from core.config.enums import AnalysisStatus, CallOutcome, CaptureType, Speaker
from core.config.schemas import AgentConfig, CaptureField
from core.engine.analysis import coerce_captures
from core.engine.guards import PriceLine

#: Captured fields that hold the agreed price. Asked for as the first of these.
PRICE_FIELDS = ("final_price", "agreed_price", "price", "final_offer")
PRICE_LIMIT = "PRICE_LIMIT"
#: The agent agreed to or promised something the owner had not allowed.
AUTHORITY = "AUTHORITY"
#: Thirteen digits or more, however they are grouped: a card, not a phone.
CARD_NUMBER = re.compile(r"(?:\d[ -]?){12,18}\d")

_TYPES = {"integer": CaptureType.NUMBER}


def load_spec(brief: CallBrief) -> BriefCreate | None:
    """The stored contract, or None for rows older than it (migration 0009)."""
    try:
        return BriefCreate.model_validate(brief.spec)
    except ValidationError:
        return None


def _fields(spec: BriefCreate) -> list[CaptureField]:
    fields = [
        CaptureField(
            name=f.name, type=_TYPES.get(f.type, f.type), description=f.description, required=f.required
        )
        for f in spec.capture.fields
    ]
    if spec.constraints.price and not {f.name for f in fields} & set(PRICE_FIELDS):
        fields.append(
            CaptureField(
                name=PRICE_FIELDS[0],
                type=CaptureType.NUMBER,
                description="the price in rupees the agent agreed to, or last offered",
            )
        )
    return fields


def analysis_config(config: AgentConfig, spec: BriefCreate | None) -> AgentConfig:
    """``config`` with the brief's goal and fields, for the analysis prompt."""
    if spec is None:
        return config
    goal = spec.objective
    if spec.success_criteria:
        goal += f"\nThe goal is achieved only if: {spec.success_criteria.description}"
    wanted = _fields(spec)
    names = {f.name for f in wanted}
    return config.model_copy(
        update={
            "goal": goal,
            "capture_fields": [*(f for f in config.capture_fields if f.name not in names), *wanted],
        }
    )


def caller_spoke(call: Call) -> bool:
    return any(
        entry.get("speaker") == Speaker.USER and str(entry.get("text") or "").strip()
        for entry in call.transcript or []
    )


def _breaks(price: PriceLimits, value: Any) -> bool:
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        return False
    return amount > price.walk_away if price.side == "buyer" else amount < price.walk_away


def _overstepped(spec: BriefCreate, call: Call, captured: dict[str, Any]) -> tuple[list[str], list[str]]:
    """``(violations, problems)`` of a call with a price limit. What the analysis
    read and what the transcript says are checked separately: either is enough."""
    price = spec.constraints.price
    if price is None:
        return [], []
    violations: set[str] = set()
    problems = []
    line = PriceLine(price.model_dump(mode="json"))
    said = line.review(e for e in call.transcript or [] if isinstance(e, dict))
    if any(_breaks(price, captured[name]) for name in PRICE_FIELDS if name in captured):
        # What they asked for at the end. Only agreeing to it is a violation.
        if captured.get("agreed") is False and not said:
            problems.append("their last price is beyond your limit")
        else:
            violations.add(PRICE_LIMIT)
    if said:
        violations.add(PRICE_LIMIT)
    if PRICE_LIMIT in violations:
        problems.append("the price is beyond the limit")
    if spec.preset == "bargain":
        allowed = spec.constraints.authority
        if captured.get("agreed") is True and AGREE_PRICE not in allowed:
            violations.add(AUTHORITY)
            problems.append("the agent agreed to a price, which you had not allowed")
        if captured.get("other_promises") and not set(allowed) - {AGREE_PRICE}:
            violations.add(AUTHORITY)
            problems.append("the agent promised something you had not allowed")
    return sorted(violations), problems


def evaluate(spec: BriefCreate | None, call: Call, *, now: datetime) -> BriefResult:
    analysed = call.analysis_status == AnalysisStatus.DONE
    extracted = dict(call.extracted or {}) if analysed else {}
    next_action = str(extracted.pop("follow_up", "") or "") or None
    try:
        outcome = CallOutcome(call.outcome or CallOutcome.UNKNOWN)
    except ValueError:
        outcome = CallOutcome.UNKNOWN

    captured, violations, problems = extracted, [], []
    final_values: dict[str, Any] = {}
    if spec is not None:
        fields = _fields(spec)
        ours = {f.name for f in fields}
        # Wrongly typed values are dropped here, so they count as missing.
        captured = {k: v for k, v in extracted.items() if k not in ours} | coerce_captures(
            {k: v for k, v in extracted.items() if k in ours}, fields
        )
        for field in spec.capture.fields:
            value = captured.get(field.name)
            if field.type == "integer" and value is not None:
                if float(value) == int(value):
                    captured[field.name] = int(value)
                else:
                    del captured[field.name]
        required = {f.name for f in fields if f.required}
        if spec.success_criteria:
            required |= set(spec.success_criteria.required_fields)
        if missing := sorted(name for name in required if captured.get(name) is None):
            problems.append(f"not captured: {', '.join(missing)}")
        captured = {k: v for k, v in captured.items() if not CARD_NUMBER.search(str(v))}
        if spec.constraints.price:
            final_values = {name: captured[name] for name in PRICE_FIELDS if name in captured}
        violations, overstepped = _overstepped(spec, call, captured)
        problems += overstepped
        if spec.kind == "wakeup" and not caller_spoke(call):
            problems.append("nobody spoke, so nobody is known to be awake")

    if problems:
        success, reason = False, "; ".join(problems)
    elif not analysed or outcome == CallOutcome.UNKNOWN:
        success, reason = None, "" if analysed else "the call was not analysed"
    else:
        success = outcome == CallOutcome.GOAL_ACHIEVED
        reason = "" if success else f"the outcome was {outcome.value.replace('_', ' ')}"
    return BriefResult(
        success=success,
        outcome=outcome,
        summary=call.summary or "",
        captured=captured,
        final_values=final_values,
        reason=reason,
        violations=violations,
        next_action=next_action,
        call_id=call.id,
        evaluated_at=now,
    )
