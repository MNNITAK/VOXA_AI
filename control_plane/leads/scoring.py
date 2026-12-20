"""From signals to a score (§11.2 B3). Pure: no database, no model.

The model only fills in :class:`LeadSignals`; the arithmetic and the overrides are
here, so the same conversation always gets the same score and the owner can be
shown why.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from control_plane.leads.schemas import LeadSignals, ScoringPolicy
from core.config.enums import LeadTemperature

#: Overrides, applied after the weights in this order; the last one wins.
NO_ANSWER_STREAK, NO_ANSWER_PENALTY = 3, 10
NOT_INTERESTED_MAX = 20
BOOKED_MIN = 85
OPTED_OUT = 0

#: In the order of their default weight. The names of the weights too.
SIGNALS = ("intent", "timeline", "budget", "authority", "urgency", "engagement", "sentiment")

_STRONG, _WEAK = 0.6, 0.3
_SAID = {
    "intent": ("clearly interested", "little interest"),
    "timeline": ("wants it soon", "no time in mind"),
    "budget": ("budget fits", "budget is a problem"),
    "authority": ("decides themselves", "somebody else decides"),
    "urgency": ("pressing need", "no hurry"),
    "engagement": ("engaged in the call", "hardly engaged"),
    "sentiment": ("positive", "negative"),
}
_NEXT = {
    "do_not_call": "Do not call: they asked not to be called.",
    "confirm_booking": "Confirm the booking.",
    "leave": "Leave them alone unless they get in touch.",
    "try_other_time": "Try another time of day, or send a message.",
    "call_again": "Try again later.",
    "call_now": "Call them while they are interested.",
    "answer_objection": "Answer their doubt: {objection}.",
    "follow_up": "Follow up in a few days.",
    "nurture": "Keep in touch; nothing urgent.",
}


@dataclass(frozen=True)
class LeadFacts:
    """What the platform knows for certain."""

    opted_out: bool = False
    booked: bool = False
    no_answer_streak: int = 0


@dataclass(frozen=True)
class ScoreResult:
    score: int
    temperature: LeadTemperature
    #: Points per signal.
    contributions: dict[str, int] = field(default_factory=dict)
    #: Names of the overrides that applied: ``no_answer``, ``not_interested``, ``booked``, ``opted_out``.
    overrides: tuple[str, ...] = ()


def score(signals: LeadSignals, facts: LeadFacts, policy: ScoringPolicy) -> ScoreResult:
    weights = policy.weights
    points = {
        name: round(getattr(weights, name) * value)
        for name in SIGNALS
        if (value := getattr(signals, name)) is not None
    }
    if signals.objections:
        points["objections"] = -min(weights.objection * len(signals.objections), weights.objections_max)
    total = max(0, min(100, sum(points.values())))

    overrides = []
    if facts.no_answer_streak >= NO_ANSWER_STREAK:
        total = max(0, total - NO_ANSWER_PENALTY)
        overrides.append("no_answer")
    if signals.not_interested:
        total = min(total, NOT_INTERESTED_MAX)
        overrides.append("not_interested")
    if facts.booked:
        total = max(total, BOOKED_MIN)
        overrides.append("booked")
    if facts.opted_out:
        total = OPTED_OUT
        overrides.append("opted_out")

    if total >= policy.hot_from:
        temperature = LeadTemperature.HOT
    elif total >= policy.warm_from:
        temperature = LeadTemperature.WARM
    else:
        temperature = LeadTemperature.COLD
    return ScoreResult(total, temperature, points, tuple(overrides))


def explain(signals: LeadSignals, facts: LeadFacts, result: ScoreResult) -> str:
    """Why this score, in one sentence of plain English.

    The dashboard writes its own from :func:`breakdown`, in the reader's language.
    """
    if "opted_out" in result.overrides:
        return "Asked not to be called."
    parts = []
    if "booked" in result.overrides:
        parts.append("booked")
    if "not_interested" in result.overrides:
        parts.append("said they are not interested")
    if facts.no_answer_streak:
        times = facts.no_answer_streak
        parts.append("did not answer the last call" if times == 1 else f"did not answer {times} times in a row")
    strong = [n for n in SIGNALS if (getattr(signals, n) or 0) >= _STRONG]
    weak = [n for n in SIGNALS if (v := getattr(signals, n)) is not None and v <= _WEAK]
    parts += [_SAID[n][0] for n in strong[:3]] + [_SAID[n][1] for n in weak[:2]]
    if signals.objections:
        parts.append("doubts: " + ", ".join(signals.objections[:3]))
    if not parts:
        parts.append("not much is known yet")
    text = "; ".join(parts)
    return f"{text[0].upper()}{text[1:]}."


def next_step(signals: LeadSignals, facts: LeadFacts, result: ScoreResult) -> str:
    """What to do next, as a key of ``_NEXT``."""
    if facts.opted_out:
        return "do_not_call"
    if facts.booked:
        return "confirm_booking"
    if signals.not_interested:
        return "leave"
    if facts.no_answer_streak:
        return "try_other_time" if facts.no_answer_streak >= NO_ANSWER_STREAK else "call_again"
    if result.temperature == LeadTemperature.HOT:
        return "call_now"
    if signals.objections:
        return "answer_objection"
    return "follow_up" if result.temperature == LeadTemperature.WARM else "nurture"


def step_text(step: str, signals: LeadSignals) -> str:
    return _NEXT[step].format(objection=signals.objections[0] if signals.objections else "")


def breakdown(signals: LeadSignals, facts: LeadFacts, result: ScoreResult, step: str | None) -> dict[str, Any]:
    """``step`` is None when the next action came out of the conversation instead."""
    return {
        "points": result.contributions,
        "objections": signals.objections,
        "overrides": list(result.overrides),
        "no_answer_streak": facts.no_answer_streak,
        "next": step,
    }
