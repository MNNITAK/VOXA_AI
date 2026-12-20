"""Calls made as a list: a campaign, a list of people with a reason each, a batch, a bulk retry."""

from __future__ import annotations

from typing import Any

from control_plane.db.models import CallBrief
from core.briefs.contract import LAUNCHED

#: ``call_briefs.priority``: a call somebody just asked for goes before a batch.
PRIORITY_SINGLE, PRIORITY_BULK = 50, 100


def in_a_list(brief: CallBrief) -> bool:
    return bool(brief.campaign_id) or (brief.created_by == LAUNCHED and brief.priority >= PRIORITY_BULK)


def same_list(brief: CallBrief) -> tuple[Any, ...]:
    """SQL: the calls of its list. Batches have no id, so those of a workspace are one."""
    if brief.campaign_id:
        return (CallBrief.campaign_id == brief.campaign_id,)
    return CallBrief.campaign_id.is_(None), CallBrief.created_by == LAUNCHED, CallBrief.priority >= PRIORITY_BULK


__all__ = ["PRIORITY_BULK", "PRIORITY_SINGLE", "in_a_list", "same_list"]
