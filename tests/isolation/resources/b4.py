"""B4: calling a lead again."""

from __future__ import annotations

from tests.isolation.registry import Resource, plan
from tests.isolation.resources.b3 import L, create_lead

plan(
    "lead_call",
    Resource(
        factory=create_lead,
        routes=(("POST", f"{L}/{{id}}/call-now"), ("POST", f"{L}/{{id}}/schedule")),
        path_params=("lead_id",),
        bodies={("POST", f"{L}/{{id}}/schedule"): {"at": "2030-01-01T10:00:00+05:30"}},
    ),
)
