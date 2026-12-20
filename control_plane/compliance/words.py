"""Why a call was not made, in a sentence for the person who wanted it.

The codes stay what is stored and compared; this is only what is read.
"""

from __future__ import annotations

from collections.abc import Iterable

NEEDS_APPROVAL = (
    "Your agents can call your own verified phone. Calls to other people start once Voxa has approved your workspace."
)
_USED_UP = "Your calls for today are used up. The limit starts again at midnight, Indian time."

_SENTENCES = {
    "DIALING_PAUSED": "All calls are paused at the moment. Try again in a few minutes.",
    "WORKSPACE_SUSPENDED": "Your workspace is suspended, so it makes no calls.",
    "INVALID_NUMBER": "This phone number is not valid.",
    "COUNTRY_NOT_ALLOWED": "Only Indian numbers (+91) can be called.",
    "CALLER_ID_NOT_REGISTERED": "Your workspace has no registered phone number to call other people from.",
    "NOT_APPROVED": NEEDS_APPROVAL,
    "GLOBAL_POOL_EXHAUSTED": "Voxa has no calls left for today. Try again tomorrow.",
    "USER_CAP_CALLS": _USED_UP,
    "USER_CAP_MINUTES": _USED_UP,
    "USER_CAP_USD": _USED_UP,
    "USER_CAP_TARGETS": "You have reached today's limit of different people to call.",
    "CONCURRENCY": "All lines are busy. Try again in a minute.",
    "ON_DNC": "This person asked not to be called.",
    "DND_REGISTERED": "This number is on the national Do Not Disturb list.",
    "OUTSIDE_HOURS": "Calls to other people are made between 9 am and 9 pm only.",
    "OUTSIDE_WINDOW": "It was outside the hours set for this call.",
    "FREQ_CAP_24H": "This person was already called today as often as allowed.",
    "FREQ_CAP_7D": "This person was already called this week as often as allowed.",
    "FREQ_CAP_IN_FLIGHT": "Another call to this person is in progress.",
    "SELF_CAP": "The calls to your own phone are used up for today.",
    "AGENT_NOT_READY": "The agent is switched off, or its voice service is not available.",
    "DISCLOSURE_REQUIRED": "The agent has to say that it is an AI.",
    "PROMOTIONAL_NOT_ALLOWED": "Surveys and promotional calls are not allowed.",
    "EXPIRED": "The time for this call passed before it could be made.",
    "MISSED": "The time for this call passed before it could be made.",
    "INVALID_BRIEF": "The details of this call cannot be used. Check them and try again.",
    "FOLLOWUP_OFF": "Automatic follow-up is switched off.",
    "FOLLOWUP_STOPPED": "Follow-up of this lead was stopped or paused.",
    "FOLLOWUP_SUPERSEDED": "Another call to this lead took its place.",
    "FOLLOWUP_CAP": "This lead has had all its automatic calls.",
    "LEAD_CHANGED": "The lead has changed since this call was planned.",
    "LEAD_GONE": "The lead was deleted.",
    "REJECTED_TODAY": "They declined a call today, so they are not called again that day.",
}
OTHER = "The call could not be made. Please try again later."


def why_not(codes: Iterable[str]) -> str:
    """Every reason that has words of its own, once."""
    said = dict.fromkeys(_SENTENCES[code] for code in map(str, codes) if code in _SENTENCES)
    return " ".join(said) or OTHER


__all__ = ["NEEDS_APPROVAL", "OTHER", "why_not"]
