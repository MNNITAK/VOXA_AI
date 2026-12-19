"""What a feature adds to the background work and to the public event list (§15.3).

Each feature fills in a :class:`Feature` in a file of its own, next to its code.
``control_plane.scheduler.features`` reads them all, so a builder never edits the
scheduler, the event list or another feature's file.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from control_plane.events.dispatcher import Consumer
from control_plane.events.types import EventType
from control_plane.jobs.runner import Handler


@dataclass(frozen=True)
class Feature:
    #: Workstream id, e.g. ``B3``.
    id: str
    #: Job kind -> handler, for work of a few seconds at most.
    jobs: Mapping[str, Handler] = field(default_factory=dict)
    #: The same for work that takes minutes (reading a brochure, a batch of
    #: simulated calls). One runs at a time, apart from everything else.
    slow_jobs: Mapping[str, Handler] = field(default_factory=dict)
    #: Jobs that events lead to. Called in the event's workspace. No I/O.
    consumers: tuple[Consumer, ...] = ()
    #: Events this feature emits. Users can subscribe to them from then on;
    #: until then :data:`control_plane.events.types.RESERVED` hides them.
    emits: frozenset[EventType] = frozenset()
