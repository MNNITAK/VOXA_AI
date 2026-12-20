"""How an item came out, and the words for it in every report (§11.1 P4).

The page, the notice and the assistant's voice all use these groups. They follow from
what the audit recorded, never from what the model says it did.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any, Literal

Outcome = Literal["sent", "unknown", "waiting", "looked_up", "not_done", "to_do"]

NOTHING_SENT = {"en": "nothing was sent or changed", "hi": "कुछ भेजा या बदला नहीं गया"}
#: In the order they are told.
HEADINGS: dict[str, dict[Outcome, str]] = {
    "en": {
        "sent": "Sent or created:",
        "unknown": "Started, and may have gone through. Check these:",
        "waiting": f"Prepared, waiting for your yes, {NOTHING_SENT['en']}:",
        "looked_up": f"Looked up, {NOTHING_SENT['en']}:",
        "not_done": f"Not done, {NOTHING_SENT['en']}:",
        "to_do": f"Still to do, {NOTHING_SENT['en']}:",
    },
    "hi": {
        "sent": "भेजा या बनाया गया:",
        "unknown": "शुरू हुआ था और शायद हो भी गया, इन्हें जाँच लें:",
        "waiting": f"तैयार है, आपकी हाँ का इंतज़ार है, {NOTHING_SENT['hi']}:",
        "looked_up": f"सिर्फ़ जानकारी देखी गई, {NOTHING_SENT['hi']}:",
        "not_done": f"नहीं हुआ, {NOTHING_SENT['hi']}:",
        "to_do": f"अभी बाकी है, {NOTHING_SENT['hi']}:",
    },
}


def language_of(code: str | None) -> Literal["en", "hi"]:
    return "hi" if (code or "").lower().startswith("hi") else "en"


def grouped(items: Iterable[tuple[Outcome, str]]) -> dict[str, list[str]]:
    """Outcome -> the user's own words for each item."""
    found: dict[str, list[str]] = {}
    for outcome, title in items:
        found.setdefault(outcome, []).append(title[:120])
    return found


def say(groups: Mapping[str, Any], language: str | None) -> str:
    parts = []
    for outcome, heading in HEADINGS[language_of(language)].items():
        if titles := groups.get(outcome):
            parts.append("\n".join([heading, *(f"- {title}" for title in titles)]))
    return "\n\n".join(parts)
