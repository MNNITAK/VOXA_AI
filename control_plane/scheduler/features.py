"""The features' background work, gathered (§15.3). A new feature adds its line here."""

from __future__ import annotations

from collections.abc import Iterable

from control_plane.builder.feature import FEATURE as BUILDER
from control_plane.business.feature import FEATURE as BUSINESS
from control_plane.events.dispatcher import Consumer
from control_plane.events.types import RESERVED, SUBSCRIBABLE
from control_plane.jobs import Handler
from control_plane.jobs.features import Feature
from control_plane.knowledge.feature import FEATURE as KNOWLEDGE
from control_plane.leads.feature import FEATURE as LEADS
from control_plane.leads.followup_feature import FEATURE as FOLLOWUP
from control_plane.personal.daily_feature import FEATURE as PERSONAL_DAILY
from control_plane.personal.feature import FEATURE as PERSONAL
from control_plane.personal.overnight.feature import FEATURE as OVERNIGHT
from control_plane.personal.voice_feature import FEATURE as PERSONAL_VOICE

FEATURES: tuple[Feature, ...] = (
    PERSONAL, PERSONAL_VOICE, PERSONAL_DAILY, OVERNIGHT, KNOWLEDGE, BUILDER, LEADS, FOLLOWUP, BUSINESS,
)


def _merged(tables: Iterable[dict[str, Handler]]) -> dict[str, Handler]:
    merged: dict[str, Handler] = {}
    for table in tables:
        if twice := merged.keys() & table.keys():
            raise ValueError(f"job kinds with two handlers: {sorted(twice)}")
        merged.update(table)
    return merged


def job_handlers(features: Iterable[Feature] = FEATURES) -> dict[str, Handler]:
    return _merged(dict(f.jobs) for f in features)


def slow_job_handlers(features: Iterable[Feature] = FEATURES) -> dict[str, Handler]:
    return _merged(dict(f.slow_jobs) for f in features)


def consumers(features: Iterable[Feature] = FEATURES) -> list[Consumer]:
    return [consumer for f in features for consumer in f.consumers]


def subscribable(features: Iterable[Feature] = FEATURES) -> list[str]:
    """Event types to offer to users: all but those nothing emits yet."""
    hidden = {t.value for t in RESERVED} - {t.value for f in features for t in f.emits}
    shown = [t for t in SUBSCRIBABLE if t not in hidden]
    families = {t.split(".")[0] for t in shown if not t.endswith("*")}
    return sorted(t for t in shown if t == "*" or not t.endswith(".*") or t.split(".")[0] in families)
