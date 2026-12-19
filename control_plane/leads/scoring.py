"""From signals to a score (§11.2 B3). B3 writes the body. Pure: no database, no model.

The model only fills in :class:`LeadSignals`; the arithmetic and the overrides are
here, so the same conversation always gets the same score and the owner can be
shown why.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from control_plane.leads.schemas import LeadSignals, ScoringPolicy
from core.config.enums import LeadTemperature

#: Overrides, applied after the weights in this order; the last one wins.
NO_ANSWER_STREAK, NO_ANSWER_PENALTY = 3, 10
NOT_INTERESTED_MAX = 20
BOOKED_MIN = 85
OPTED_OUT = 0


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
    raise NotImplementedError
