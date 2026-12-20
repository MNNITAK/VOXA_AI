"""Which events the owner is told about, and in which words."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, ValidationError

from control_plane.compliance.words import why_not
from control_plane.db.models import Event
from control_plane.events.types import EventType
from control_plane.personal.overnight.outcomes import language_of, say
from core.briefs.contract import PERSONAL_KINDS
from core.briefs.daily import EVENING, MORNING
from core.config.settings import get_settings

TELEGRAM, EMAIL, DASHBOARD = "telegram", "email", "dashboard"
CHANNELS = (TELEGRAM, EMAIL, DASHBOARD)


class NotifyPrefs(BaseModel):
    """The contents of ``user_profile.notify_prefs``. Everything is on by default."""

    model_config = ConfigDict(extra="ignore")

    telegram: bool = True
    email: bool = True
    dashboard: bool = True
    #: Event types not to be told about, e.g. ``payment.received``.
    muted: list[str] = []
    #: Of the daily summary: ``en`` or ``hi``. The other notices are English.
    language: str = "en"

    @classmethod
    def load(cls, stored: Any) -> NotifyPrefs:
        try:
            return cls.model_validate(stored or {})
        except ValidationError:
            return cls()  # a broken preference must not silence anything

    def allow(self, channel: str, event_type: str) -> bool:
        return event_type in SECURITY or (getattr(self, channel) and event_type not in self.muted)


@dataclass(frozen=True)
class Notice:
    title: str
    body: str
    channels: tuple[str, ...] = CHANNELS

    def as_dict(self) -> dict[str, str]:
        return {"title": self.title, "body": self.body}


#: Sent whatever the preferences say: silence is what an intruder would want.
SECURITY = frozenset({EventType.PIN_LOCKED.value, EventType.PHONE_CLAIM_REQUESTED.value})


def _when(value: Any, tz: str | None) -> str | None:
    """``19 Dec, 14:05 IST`` in the reader's zone, from an ISO time."""
    try:
        at = datetime.fromisoformat(value)
        local = at.astimezone(ZoneInfo(tz or get_settings().default_timezone))
    except (TypeError, ValueError, KeyError, OSError, OverflowError):
        return None
    return f"{local.day} {local:%b, %H:%M %Z}"


def _pin_locked(p: dict[str, Any], tz: str | None) -> Notice:
    until = _when(p.get("retry_at"), tz)
    who = "for every caller ID" if p.get("all_callers") else "for that caller"
    return Notice(
        "Your phone PIN is locked",
        "A wrong PIN was entered several times on a call to your Voxa assistant. The PIN is now "
        f"blocked {who}{f' until {until}' if until else ' for a while'}. Nobody got in with it. "
        "If this was not you, choose a new PIN in your dashboard.",
    )


def _connector_error(p: dict[str, Any], _tz: str | None) -> Notice:
    name = str(p.get("connector_id") or "A connection").replace("_", " ").capitalize()
    return Notice(
        f"{name} needs reconnecting",
        "Access was refused or has expired, so your assistant cannot use it. "
        "Reconnect it on the Connectors page.",
    )


def _payment(p: dict[str, Any], _tz: str | None) -> Notice:
    paise = p.get("amount_paise")
    known = type(paise) is int and 0 < paise < 10**15
    amount = f"{p.get('currency') or 'INR'} {paise / 100:,.2f}" if known else "A payment"
    test = " This was a test payment: no money moved." if p.get("test_mode") else ""
    return Notice("Payment received", f"{amount} was paid through a payment link.{test}")


def _webhook_disabled(p: dict[str, Any], _tz: str | None) -> Notice:
    what = "took too long to answer" if p.get("reason") == "slow" else "failed"
    return Notice(
        "A webhook was switched off",
        f"{p.get('host') or 'Your endpoint'} {what} {p.get('failures') or 'many'} times in a row. "
        "Fix it, then switch it on again on the Webhooks page.",
    )


def _opt_out(p: dict[str, Any], _tz: str | None) -> Notice:
    return Notice(
        "Someone may not want more calls",
        "A person seemed to ask for no more calls but did not confirm it. They are on your "
        "do-not-call list until you review it.",
    )


#: Failure reasons that end with the day.
_DAILY = {
    "USER_CAP_CALLS": "your calls for today are used up",
    "USER_CAP_MINUTES": "your call minutes for today are used up",
    "USER_CAP_USD": "your spending limit for today is reached",
    "USER_CAP_TARGETS": "you have called as many different people as allowed today",
    "SELF_CAP": "the calls to your own phone are used up for today",
    "GLOBAL_POOL_EXHAUSTED": "Voxa has no calls left for today",
}
_RESET = "The limits start again at midnight Indian time, and the Usage page shows them."


def _from(now: Any, at: Any, tz: str | None) -> str:
    """``tomorrow from 10:00``, or the day."""
    try:
        zone = ZoneInfo(tz or get_settings().default_timezone)
        start, today = (datetime.fromisoformat(value).astimezone(zone) for value in (at, now))
    except (TypeError, ValueError, KeyError, OSError, OverflowError):
        return "later"
    day = "tomorrow" if (start.date() - today.date()).days == 1 else f"on {start.day} {start:%b}"
    return f"{day} from {start:%H:%M}"


def _cap(p: dict[str, Any], tz: str | None) -> Notice:
    codes = p.get("reasons")
    said = [_DAILY[code] for code in (codes if isinstance(codes, list) else []) if code in _DAILY]
    which = "; ".join(said) or "a usage limit is reached"
    if type(count := p.get("count")) is int and count > 0:
        calls = f"{count} call{'s' if count > 1 else ''}{f' of “{p["list"]}”' if p.get('list') else ''}"
        on = _from(p.get("at"), p.get("continues_at"), p.get("tz") or tz)
        return Notice(
            "Daily limit reached", f"{calls} continue{'' if count > 1 else 's'} {on}, because {which}."
        )
    return Notice("Usage limit reached", f"{which[0].upper()}{which[1:]}. {_RESET}")


def _report(p: dict[str, Any], _tz: str | None) -> Notice:
    title, where = {
        "en": ("Your overnight list", "The answers, and what needs your yes, are on the Overnight page of the dashboard."),
        "hi": ("आपके रात के काम", "जवाब, और जिनमें आपकी हाँ चाहिए, डैशबोर्ड के “रात के काम” पेज पर हैं।"),
    }[language_of(p.get("language"))]
    return Notice(title, "\n\n".join(filter(None, [say(p, p.get("language")), where])))


def own_call(kind: str, preset: Any) -> str:
    """What the owner calls it."""
    if preset in (MORNING, EVENING):
        return "morning briefing" if preset == MORNING else "evening wrap-up"
    return "wake-up call" if kind == "wakeup" else "reminder call"


def _brief_failed(p: dict[str, Any], tz: str | None) -> Notice | None:
    """Only alarms, reminders and single calls that a daily limit stopped: a campaign
    would send one message per number."""
    kind = str(p.get("kind"))
    limit = _DAILY.get(str(p.get("failure_reason")))
    if kind not in PERSONAL_KINDS:
        if not limit or p.get("campaign_id"):
            return None
        at = _when(p.get("run_at"), tz)
        who = p.get("target_name") or p.get("target_phone")
        return Notice(
            "Not called: daily limit reached",
            f"Your call{f' to {who}' if who else ''}{f' of {at}' if at else ''} was not made: {limit}. {_RESET} "
            "Ask for the call again then.",
        )
    what = own_call(kind, p.get("preset"))
    when = _when(p.get("run_at"), tz)
    code = str(p.get("failure_reason") or "unknown")
    of = f"Your {what}{f' of {when}' if when else ''}"
    tries = p.get("attempts_made")
    rang_late = code == "MISSED" and type(tries) is int and tries > 0  # no time for another try
    if rang_late or code in ("MAX_ATTEMPTS", "NO_ANSWER", "BUSY", "DECLINED"):
        rang = f"rang {tries} times" if type(tries) is int and tries > 1 else "rang"
        return Notice(f"You missed your {what}", f"{of} {rang}, but nobody picked up.")
    known = {"MISSED": "our system was late, and it does not ring more than 15 minutes after its time", **_DAILY}
    reason = f": {known[code]}." if code in known else f". {why_not((code,))}"
    return Notice(f"Your {what} did not happen", f"{of} could not be made{reason}")


def _claim(p: dict[str, Any], tz: str | None) -> Notice:
    until = _when(p.get("until"), tz)
    return Notice(
        "Someone is claiming your phone number",
        f"Another Voxa account asked to use {p.get('label') or 'a number'} that is verified in yours. "
        f"It becomes theirs {f'on {until}' if until else 'in a few days'} unless you block it in your "
        "dashboard.",
    )


def _knowledge_failed(p: dict[str, Any], _tz: str | None) -> Notice:
    return Notice(
        "A document could not be read",
        f"{p.get('title') or 'A document'} was not added to your agent's knowledge. "
        f"{p.get('error') or 'Please try again.'}",
    )


def _callback(p: dict[str, Any], _tz: str | None) -> Notice:
    return Notice(
        "A caller is waiting for an answer",
        f"Your agent could not answer this and promised a call back: {p.get('question') or 'see the call'}",
    )


def _appointment(p: dict[str, Any], tz: str | None) -> Notice:
    when = _when(p.get("start"), tz)
    phone = f", {p['phone_number']}" if p.get("phone_number") else ""
    return Notice(
        f"New appointment{f': {when}' if when else ''}",
        f"{p.get('caller_name') or 'A caller'}{phone}. For: {p.get('purpose') or 'not said'}. "
        "Your agent booked it on a call, and it is in your calendar.",
    )


def _quality_check(p: dict[str, Any], _tz: str | None) -> Notice:
    return Notice(
        "Your quality check is done",
        f"{p.get('passed') or 0} of {p.get('total') or 0} simulated calls went well.",
        (DASHBOARD,),
    )


#: Figure -> its line, in the order shown. A line whose figure is 0 is left out.
_DIGEST = {
    "en": {
        "title": "Your business on {day}",
        "calls": "Calls: {calls} ({inbound} incoming)",
        "rang": "Answered: {answered} of {rang} outgoing calls",
        "new_leads": "New leads: {new_leads}",
        "hot_leads": "Hot leads: {hot_leads} ({names})",
        "missed": "Waiting for you: {missed}. Nobody has called them back yet",
        "appointments": "Appointments in the next 24 hours: {appointments}",
        "followups": "Calls planned for the next 24 hours: {followups}",
        "end": "Open your dashboard to see who they are. You can switch this summary off on its home page.",
    },
    "hi": {
        "title": "{day} को आपका कारोबार",
        "calls": "कॉल: {calls} ({inbound} आईं)",
        "rang": "जवाब मिला: {rang} में से {answered} कॉल पर",
        "new_leads": "नए लीड: {new_leads}",
        "hot_leads": "हॉट लीड: {hot_leads} ({names})",
        "missed": "आपका इंतज़ार कर रहे हैं: {missed}। इन्हें अभी तक वापस कॉल नहीं गई",
        "appointments": "अगले 24 घंटों में अपॉइंटमेंट: {appointments}",
        "followups": "अगले 24 घंटों में तय कॉल: {followups}",
        "end": "ये कौन हैं, यह देखने के लिए डैशबोर्ड खोलें। यह सारांश आप वहीं होम पेज पर बंद कर सकते हैं।",
    },
}
_HINDI_MONTHS = "जनवरी फ़रवरी मार्च अप्रैल मई जून जुलाई अगस्त सितंबर अक्टूबर नवंबर दिसंबर".split()


def _digest(p: dict[str, Any], _tz: str | None) -> Notice | None:
    hindi = p.get("language") == "hi"
    words = _DIGEST["hi" if hindi else "en"]
    try:
        on = date.fromisoformat(str(p.get("day")))
    except ValueError:
        return None
    names = ", ".join(str(name) for name in p.get("hot_names") or [])
    lines = [
        words[figure].format(**{"inbound": 0, "answered": 0, **p, "names": names})
        for figure in words if figure not in ("title", "end") and p.get(figure)
    ]
    day = f"{on.day} {_HINDI_MONTHS[on.month - 1] if hindi else f'{on:%B}'}"
    return Notice(words["title"].format(day=day), "\n".join([*lines, "", words["end"]]))


def _custom(p: dict[str, Any], _tz: str | None) -> Notice:
    wanted = p.get("channels")
    if not isinstance(wanted, list | tuple) or not wanted:
        wanted = (DASHBOARD,)
    return Notice(
        str(p.get("title") or "Voxa"), str(p.get("body") or ""), tuple(c for c in CHANNELS if c in wanted)
    )


_BUILDERS: dict[str, Callable[[dict[str, Any], str | None], Notice | None]] = {
    EventType.PIN_LOCKED: _pin_locked,
    EventType.CONNECTOR_ERROR: _connector_error,
    EventType.PAYMENT_RECEIVED: _payment,
    EventType.WEBHOOK_DISABLED: _webhook_disabled,
    EventType.OPT_OUT_UNCONFIRMED: _opt_out,
    EventType.USAGE_CAP_REACHED: _cap,
    EventType.DEFERRED_REPORT_READY: _report,
    EventType.BRIEF_FAILED: _brief_failed,
    EventType.PHONE_CLAIM_REQUESTED: _claim,
    EventType.KNOWLEDGE_FAILED: _knowledge_failed,
    EventType.CALLBACK_REQUESTED: _callback,
    EventType.APPOINTMENT_BOOKED: _appointment,
    EventType.QUALITY_CHECK_COMPLETED: _quality_check,
    EventType.DIGEST_READY: _digest,
    EventType.NOTIFICATION_CREATED: _custom,
}


def notice_for(event: Event, tz: str | None = None) -> Notice | None:
    """The message for an event, or None when it is not worth one."""
    build = _BUILDERS.get(event.type)
    return build(event.payload or {}, tz) if build else None


def admin_notice(event: Event) -> Notice:
    """``system.*`` events, for the platform's operators."""
    facts = ", ".join(f"{k}: {v}" for k, v in sorted((event.payload or {}).items()) if v is not None)
    return Notice(f"Voxa: {event.type}", facts)
