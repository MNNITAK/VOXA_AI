"""The two daily calls to oneself: briefs of kind ``reminder`` with one of these presets (§11.1 P6)."""

from __future__ import annotations

MORNING = "morning_briefing"
EVENING = "evening_wrapup"
DAILY_PRESETS: frozenset[str] = frozenset({MORNING, EVENING})

#: In ``calls.call_metadata``: whether whoever answered said that they are the owner. A
#: no is ``False`` and counts for the rest of the call. Until it is ``True``, such a call has no personal tools and the model knows nothing private.
OWNER_CONFIRMED = "owner_confirmed"
