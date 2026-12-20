"""Times as people say them in Hindi, English and Hinglish (ARCHITECTURE §11.1 P3).

Pure rules: no clock of its own and no model. What they cannot read is None.

The text becomes words with a meaning (``_VOCABULARY``); then each rule looks for
its pattern among them: how long from now, how often, which day, what time. A
time is read back before anything is done with it, so a rule prefers the likely
reading, and says ``ambiguous`` when there are two.
"""

from __future__ import annotations

import functools
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo


@dataclass(frozen=True)
class ParsedTime:
    #: Aware, in the zone that was asked for, and later than ``now``.
    at: datetime
    #: RFC 5545, for "every day at six".
    recurrence: str | None = None
    #: No time of day was said, or morning and evening are both possible: ask.
    ambiguous: bool = False
    #: The part of the text that was the time, so that the rest is the subject.
    matched: str = ""


#: Until then "tomorrow morning" is the one about to come (finding 19).
SMALL_HOURS = 4
DAYS = ("MO", "TU", "WE", "TH", "FR", "SA", "SU")
#: When only a part of the day was said. A guess, always marked ``ambiguous``.
_USUAL = {"morning": 8, "noon": 13, "evening": 18, "night": 21}
MAX_AWAY = timedelta(days=5 * 365)


# -- vocabulary ---------------------------------------------------------------

_NUMBERS = """
1 one ek एक | 2 two do दो | 3 three teen tin तीन | 4 four char chaar चार | 5 five paanch panch पांच पाँच
6 six chhe che chhah chah chhai छह छः छे छ | 7 seven saat सात | 8 eight aath ath आठ | 9 nine nau नौ
10 ten das dus दस | 11 eleven gyarah gyara ग्यारह | 12 twelve barah baarah bara बारह | 13 thirteen terah तेरह
14 fourteen chaudah चौदह | 15 fifteen pandrah pandra पंद्रह पन्द्रह | 16 sixteen solah सोलह
17 seventeen satrah सत्रह | 18 eighteen atharah अठारह | 19 nineteen unnis उन्नीस | 20 twenty bees bis बीस
21 ikkis इक्कीस | 22 bais baees बाईस बाइस | 23 teis तेईस तेइस | 24 chaubis चौबीस | 25 pachees pachis पच्चीस
26 chabbis छब्बीस | 27 sattais सत्ताईस सत्ताइस | 28 atthais अट्ठाईस अट्ठाइस | 29 untis उनतीस उन्तीस
30 thirty tees tis तीस | 31 ikattis इकतीस इकत्तीस | 35 paintis पैंतीस | 40 forty chalis chaalees चालीस
45 paintalis पैंतालीस | 50 fifty pachas pachaas पचास | 55 pachpan पचपन | 60 sixty साठ
"""
_ORDINALS = """
1 first pehli pahli पहली | 2 second doosri dusri दूसरी | 3 third teesri tisri तीसरी | 4 fourth chauthi चौथी
5 fifth paanchvi पांचवीं पाँचवीं
"""
_WEEKDAYS = """
0 monday mon somvaar somvar somwar somwaar sombar सोमवार | 1 tuesday tue tues mangalvaar mangalvar mangalwar mangal मंगलवार मंगल
2 wednesday wed budhvaar budhvar budhwar budh बुधवार बुध
3 thursday thu thurs guruvaar guruvar guruwar brihaspativar veervar गुरुवार गुरूवार बृहस्पतिवार वीरवार
4 friday fri shukravaar shukravar shukrawar shukrvar शुक्रवार जुम्मा | 5 saturday shanivaar shanivar shaniwar शनिवार
6 sunday ravivaar ravivar raviwar itvaar itvar itwar रविवार इतवार
"""
_MONTHS = """
1 january jan janvari janwari जनवरी | 2 february feb farvari farwari फरवरी | 3 march mar मार्च | 4 april apr aprail अप्रैल
5 may mai मई | 6 june jun जून | 7 july jul julai जुलाई | 8 august aug agast अगस्त
9 september sep sept sitambar सितंबर सितम्बर | 10 october oct aktubar अक्टूबर अक्तूबर
11 november nov navambar नवंबर नवम्बर | 12 december dec disambar दिसंबर दिसम्बर
"""
_WORDS = {
    "day:0": "today aaj aj आज",
    "day:1": "tomorrow tmrw tomorow kal कल उद्या",
    "day:2": "parso parson परसों परसो overmorrow",
    "day:3": "tarson narson नरसों तरसों",
    "tonight": "tonight",
    "part:morning": "morning mornings subah subha savere sawere tadke bhor सुबह सवेरे तड़के भोर सकाळी",
    "part:noon": "afternoon afternoons dopahar dophar dopehar दोपहर दुपहर",
    "part:evening": "evening evenings shaam sham शाम सायं संध्याकाळी",
    "part:night": "night nights raat rat रात",
    "noon": "noon midday",
    "midnight": "midnight",
    "am": "am a.m a.m.",
    "pm": "pm p.m p.m.",
    "oclock": "baje bajey baj बजे बज वाजता o'clock oclock",
    "past_hour": "bajke bajkar bajkr बजकर बजके",
    "half": "half aadha aadhe adha adhe aadhi आधा आधे आधी",
    "quarter": "quarter",
    "past": "past",
    "to": "to",
    "plus:15": "sawa sava सवा",
    "plus:30": "sadhe saadhe sade साढ़े साढे",
    "plus:-15": "paune pone pauney paun पौने पौन",
    "fixed:90": "dedh derh डेढ़ डेढ",
    "fixed:150": "dhai dhaai adhai ढाई अढ़ाई",
    "unit:1": "minute minutes min mins minat मिनट मिनिट",
    "unit:60": "hour hours hr hrs ghanta ghante ghanton घंटा घंटे घंटों घण्टा घण्टे",
    "unit:1440": "day days din dino दिन दिनों",
    "unit:10080": "week weeks hafta hafte haftey saptah हफ्ता हफ्ते हफ़्ते हफ़्ता सप्ताह",
    "month": "month months mahina mahine maheene महीना महीने",
    "in": "in within",
    "after": "after baad bad later hence बाद नंतर",
    "mein": "mein me main में मे",
    "from": "from",
    "from_now": "now abhi अभी",
    "next": "next agle agla agli aane aanewale coming अगले अगला अगली",
    "this": "this is isi इस इसी",
    "every": "every each har हर",
    "daily": "daily everyday roz roj rozana rozaana रोज रोज़ रोजाना रोज़ाना प्रतिदिन",
    "weekdays": "weekdays weekday",
    "weekends": "weekends weekend",
    "until": "se till through से",
    "and": "and aur & kar और कर",
    "date_of": "tarikh tareekh taarikh तारीख तारीख़",
    "at": "at around by about",
    "on": "on ko ke ki ka को के की का of the",
    "same": "same",
    "time": "time waqt samay वक्त वक़्त समय टाइम",
    "a": "a an",
    "not": "no not nahi nahin nahii nai नहीं sorry actually instead balki बल्कि",
    "or": "or ya या",
}
#: Plurals that mean a habit: "Mondays at 7".
_HABIT = ("mondays", "tuesdays", "wednesdays", "thursdays", "fridays", "saturdays", "sundays")
#: Abbreviations that are ordinary words too. They need one of these before them.
_SHORT_DAYS = {"sat": 5, "sun": 6}
_BEFORE_SHORT = ("on", "next", "this", "every")


_DIGITS = {0x966 + n: str(n) for n in range(10)}


def _normal(text: str) -> str:
    return unicodedata.normalize("NFC", text.replace("’", "'")).lower()


@functools.cache
def _vocabulary() -> dict[str, tuple[str, Any]]:
    found: dict[str, tuple[str, Any]] = {}
    tables = (("number", _NUMBERS), ("ordinal", _ORDINALS), ("weekday", _WEEKDAYS), ("month_name", _MONTHS))
    for kind, table in tables:
        for entry in re.split(r"[|\n]", table):
            if entry.strip():
                value, *words = entry.split()
                found.update({_normal(word): (kind, int(value)) for word in words})
    for name, words_of in _WORDS.items():
        kind, _, text = name.partition(":")
        meaning = (kind, int(text) if text.lstrip("-").isdigit() else text)
        found.update({_normal(word): meaning for word in words_of.split()})
    found.update({word: ("habit", day) for day, word in enumerate(_HABIT)})
    return found


@dataclass
class _Word:
    kind: str
    value: Any
    start: int
    end: int
    raw: str
    used: bool = False


#: Not ``\w``: it would cut Indic vowel signs off their letters.
_SPLIT = re.compile(
    r"\d{1,2}[:.]\d{2}(?!\d)|\d{1,2}\.\d(?!\d)|\d{1,4}[/-]\d{1,2}(?:[/-]\d{2,4})?|\d+|[ap]\.m\.?|[^\s\d,;!?।()\"“”]+"
)


def _words(text: str) -> list[_Word]:
    """``text`` is normalised already, so positions fit it."""
    words: list[_Word] = []
    for found in _SPLIT.finditer(text):
        raw, kind, value = found.group(), "other", None
        bare = raw.strip(".-:'")
        before = words[-1] if words else None
        if re.fullmatch(r"\d{1,2}[:.]\d{2}", raw):
            hour, minute = map(int, re.split("[:.]", raw))
            if hour < 24 and minute < 60:
                kind, value = "clock", (hour, minute)
        elif re.fullmatch(r"\d{1,2}\.\d", raw):
            kind, value = "decimal", float(raw)
        elif re.fullmatch(r"\d{1,4}[/-]\d{1,2}([/-]\d{2,4})?", raw):
            kind, value = "date", tuple(map(int, re.split("[/-]", raw)))
        elif raw.isdigit():
            kind, value = "number", int(raw)
        elif bare in ("st", "nd", "rd", "th") and before and before.kind == "number" and before.end == found.start():
            before.kind, before.end = "ordinal", found.end()
            continue
        elif bare in _SHORT_DAYS and before and before.kind in _BEFORE_SHORT:
            kind, value = "weekday", _SHORT_DAYS[bare]
        else:
            kind, value = _vocabulary().get(raw) or _vocabulary().get(bare) or ("other", None)
        if (  # "twenty five" is one number
            kind == "number" and before and before.raw in ("twenty", "thirty", "forty", "fifty")
            and not raw.isdigit() and value < 10
        ):
            before.value, before.end, before.raw = before.value + value, found.end(), raw
            continue
        if before and before.kind == "number" and raw in ("more", "extra"):
            continue  # five more minutes
        if kind == "unit" and len(words) > 1 and before.raw in ("aur", "और") and words[-2].kind == "number":
            words.pop()  # paanch aur minute
        words.append(_Word(kind, value, found.start(), found.end(), raw))
    return words


#: A number before another word counts things: "2 tablets", "teen logon ko". Not after these, or before those.
_PLACES = ("at", "number", "day", "tonight", "part", "weekday", "month_name", "half", "quarter", "past", "to", "and",
           "not", "or", "plus", "every", "oclock")
_ASKS = frozenset(
    "remind please pls plz call ring wake phone tell yaad uthana uthao utha jagana jaga bata batana "
    "याद उठाना उठाओ उठा जगाना कॉल फोन फ़ोन बताना works".split()
)


def _leave_out_counts(words: list[_Word]) -> list[_Word]:
    for i, word in enumerate(words[:-1]):
        then, before = words[i + 1], words[i - 1] if i else None
        if word.kind != "number" or then.kind != "other" or then.raw.strip(".-:'") in _ASKS:
            continue
        # "to take at 7 ..." names a time, "to 3 people" does not.
        if before and (before.kind in _PLACES and (before.kind != "to" or i > 1 and words[i - 2].kind in _NUMERIC)):
            continue
        word.kind, word.value = "other", None
    return words


# -- rules --------------------------------------------------------------------


@dataclass
class _Said:
    """What has been understood so far."""

    words: list[_Word]
    #: Minutes from now.
    away: int | None = None
    day: date | None = None
    #: "Today" was said, so it cannot mean another day.
    today: bool = False
    tomorrow: bool = False
    weekday: int | None = None
    next_week: bool = False
    rule: str | None = None
    by_day: list[int] = field(default_factory=list)
    month_day: int | None = None
    part: str | None = None
    clock: tuple[int, int] | None = None
    #: "At the same time".
    same_time: bool = False
    #: The hour is on a 24-hour clock.
    exact: bool = False
    #: Days named one by one, as offsets from today or weekdays, and the parts of the day.
    days: list[str] = field(default_factory=list)
    parts: list[str] = field(default_factory=list)
    #: A time was said that does not exist or cannot be kept.
    broken: bool = False

    def at(self, index: int) -> _Word:
        return self.words[index] if 0 <= index < len(self.words) else _Word("end", None, 0, 0, "")

    def use(self, start: int, count: int = 1) -> None:
        for word in self.words[start : start + count]:
            word.used = True


def _amount(said: _Said, i: int) -> tuple[int, int] | None:
    """``(minutes, words)`` of a length of time beginning here."""
    word, then, third = said.at(i), said.at(i + 1), said.at(i + 2)
    if word.kind == "number" and then.kind == "unit":
        return word.value * then.value, 2
    if word.kind == "decimal" and then.kind == "unit":
        return round(word.value * then.value), 2
    if word.kind == "number" and [said.at(i + n).kind for n in range(1, 5)] == ["and", "a", "half", "unit"]:
        unit = said.at(i + 4).value
        return word.value * unit + unit // 2, 5  # two and a half hours
    if word.kind == "fixed" and then.kind == "unit" and then.value >= 60:
        return word.value * then.value // 60, 2
    if word.kind == "plus" and then.kind == "number" and third.kind == "unit":
        return then.value * third.value + word.value * third.value // 60, 3
    if word.kind == "plus" and then.kind == "unit" and then.value == 60:
        return 60 + word.value, 2  # sawa ghanta, paun ghanta
    if word.kind == "half" and then.kind == "a" and third.kind == "unit":
        return third.value // 2, 3
    if word.kind in ("half", "a") and then.kind == "unit":
        return (then.value // 2 if word.kind == "half" else then.value), 2
    return None


#: Said around a length of time without changing it: "in like ten minutes", "haan, das minute".
_ROUGHLY = frozenset(
    "more another extra like just maybe say roughly approximately exactly only bas sirf lagbhag karib kareeb takriban बस सिर्फ लगभग करीब "
    "yes yeah ok okay please haan ji um uh make it do kar हाँ हां जी".split()
)


def _durations(said: _Said) -> None:
    alone = all(w.kind in ("at", "unit", *_NUMERIC, "half", "a", "and") or w.raw in _ROUGHLY for w in said.words)
    i = 0
    while i < len(said.words):
        first = _amount(said, i)
        if first is None:
            i += 1
            continue
        minutes, count = first
        gap = 1 if said.at(i + count).kind == "and" else 0
        unit = said.at(i + count - 1).value
        part = i + count + gap
        if said.at(part).kind == "a":
            part += 1
        share = {"half": 2, "quarter": 4}.get(said.at(part).kind)
        if share and unit > 1 and said.at(part + 1).kind not in ("unit", "past", "to"):
            minutes, count, gap = minutes + unit // share, part + 1 - i, 0  # an hour and a half
        more = _amount(said, i + count + gap)
        if gap and not more and said.at(i + count + gap).kind in ("a", "number", "plus"):
            said.broken = True  # "an hour and a bit"
        if more and said.at(i + count - 1).value > 1:
            minutes, count = minutes + more[0], count + gap + more[1]
        lead, trail = i - 1, i + count
        while lead > 0 and (said.at(lead).kind == "at" or said.at(lead).raw in _ROUGHLY):
            lead -= 1  # in about ten minutes
        if said.at(trail).kind == "on" and said.at(trail + 1).kind == "after":
            trail += 1  # das minute ke baad
        before, after = said.at(lead), said.at(trail)
        if said.at(i - 1).kind == "every":  # every 2 days; every 3 hours is too often
            if minutes % 1440 or not minutes:
                said.broken = True
            elif minutes % 10080:
                said.rule = f"FREQ=DAILY;INTERVAL={minutes // 1440}"
            else:
                said.rule = f"FREQ=WEEKLY;INTERVAL={minutes // 10080}"
            said.use(i - 1, count + 1)
            return
        from_now = after.kind == "from" and said.at(i + count + 1).kind == "from_now"
        if before.kind in ("in", "after") or after.kind in ("after", "mein") or from_now or alone:
            said.away = minutes
            said.use(i, count)
            if before.kind in ("in", "after"):
                before.used = True
            if from_now:
                said.use(i + count, 2)
            elif after.kind in ("after", "mein"):
                after.used = True
            return
        i += count


def _habits(said: _Said) -> None:
    for i, word in enumerate(said.words):
        if word.used:
            continue
        before, then, third = said.at(i - 1), said.at(i + 1), said.at(i + 2)
        if word.kind == "daily":
            said.rule = "FREQ=DAILY"
            said.use(i)
        elif word.kind == "habit":
            said.by_day.append(word.value)
            said.use(i)
        elif word.kind in ("weekdays", "weekends"):
            said.by_day += range(5) if word.kind == "weekdays" else (5, 6)
            said.use(i)
            before.used = before.used or before.kind == "every"
        elif word.kind == "weekday" and then.kind in ("until", "to") and third.kind == "weekday":
            last = third.value if third.value >= word.value else third.value + 7
            said.by_day += [day % 7 for day in range(word.value, last + 1)]
            said.use(i, 3)
        elif word.kind == "every":
            _every(said, i, then)
    if said.by_day:
        said.rule = "FREQ=WEEKLY;BYDAY=" + _by_day(said.by_day)


def _by_day(days: list[int]) -> str:
    return ",".join(DAYS[day] for day in sorted(set(days)))


def _every(said: _Said, i: int, then: _Word) -> None:
    if then.kind == "part":  # every morning
        said.rule = "FREQ=DAILY"
        said.use(i)
    elif then.kind == "daily" or (then.kind == "unit" and then.value == 1440):
        said.rule = "FREQ=DAILY"
        said.use(i, 2)
    elif then.kind == "unit" and then.value == 10080:
        said.rule = "FREQ=WEEKLY"
        said.use(i, 2)
    elif then.kind == "unit":
        said.broken = True  # every hour
    elif then.kind == "month":
        said.rule = "FREQ=MONTHLY"
        said.use(i, 2)
    elif then.kind == "weekday":
        said.use(i)
        j = i + 1
        while said.at(j).kind in ("weekday", "and", "every"):
            if said.at(j).kind == "weekday":
                said.by_day.append(said.at(j).value)
            said.use(j)
            j += 1


def _date(year: int, month: int, day: int) -> date | None:
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _next_date(today: date, month: int, day: int) -> date | None:
    """The first such day from ``today`` on."""
    for year in range(today.year, today.year + 5):
        found = _date(year, month, day)
        if found and found >= today:
            return found
    return None


def _days(said: _Said, today: date) -> None:
    next_month = False
    for i, word in enumerate(said.words):
        if word.used:
            continue
        before, then = said.at(i - 1), said.at(i + 1)
        if word.kind == "date":
            said.day = _numeric_date(word.value, today)
            said.broken = said.broken or said.day is None
            said.use(i)
        elif word.kind == "month_name":
            _named_month(said, i, today)
        elif word.kind == "day":
            if word.value == 1 and before.kind == "after" and said.at(i - 2).kind == "unit":
                said.day = today + timedelta(days=2)  # the day after tomorrow
                said.days.append("2")
                said.use(i - 2, 3)
                continue
            said.day = today + timedelta(days=word.value)
            said.days.append(str(word.value))
            said.today, said.tomorrow = word.value == 0, word.value == 1
            said.use(i)
        elif word.kind == "tonight":
            said.day, said.today, said.part = today, True, "night"
            said.days.append("0")
            said.parts.append("night")
            said.use(i)
        elif word.kind == "weekday":
            said.weekday = word.value
            said.days.append(DAYS[word.value])
            said.use(i)
            if before.kind in ("next", "this"):
                said.next_week, before.used = said.next_week or before.kind == "next", True
        elif word.kind == "next" and then.kind == "unit" and then.value == 10080:
            said.next_week = True
            said.use(i, 2)
        elif word.kind == "next" and then.kind == "month":
            next_month = True
            said.use(i, 2)

    for i, word in enumerate(said.words):  # "on the 20th", "25 tarikh": the month was not said
        marked = word.kind == "ordinal" or (word.kind == "number" and said.at(i + 1).kind == "date_of")
        if marked and not word.used and said.day is None and 1 <= word.value <= 31:
            said.month_day = word.value
            said.use(i, 2 if said.at(i + 1).kind == "date_of" else 1)
            break
    if said.day is None:
        _settle(said, today, next_month)


def _numeric_date(parts: tuple[int, ...], today: date) -> date | None:
    """``20/12``, ``20/12/2026`` as in India, or ``2026-12-20``."""
    if parts[0] > 31:
        return _date(*parts) if len(parts) == 3 else None
    if len(parts) == 2:
        return _next_date(today, parts[1], parts[0])
    return _date(parts[2] + (2000 if parts[2] < 100 else 0), parts[1], parts[0])


def _named_month(said: _Said, i: int, today: date) -> None:
    month = said.words[i]
    places = [i - 1, *([i - 2] if said.at(i - 1).kind == "on" else []), i + 1]
    for at in places:
        near = said.at(at)
        if near.kind not in ("number", "ordinal") or near.used or not 1 <= near.value <= 31:
            continue
        if said.at(at + 1).kind in ("oclock", "past_hour", "am", "pm"):
            continue  # "march 7 baje" names no day
        year = said.at(max(at, i) + 1)
        if year.kind == "number" and 2000 <= year.value < 2100:
            said.day = _date(year.value, month.value, near.value)
            year.used = True
        else:
            said.day = _next_date(today, month.value, near.value)
        said.broken = said.broken or said.day is None
        month.used = near.used = True
        return


def _settle(said: _Said, today: date, next_month: bool) -> None:
    """The day, from a day of the month or of the week."""
    if said.rule == "FREQ=MONTHLY":
        if said.month_day is None or said.month_day > 28:  # not every month has a 29th
            said.broken = True
            return
        said.rule += f";BYMONTHDAY={said.month_day}"
    if next_month:
        first = (today.replace(day=1) + timedelta(days=32)).replace(day=1)
        said.day = _date(first.year, first.month, said.month_day) if said.month_day else None
        said.broken = said.broken or said.day is None
    elif said.month_day:
        said.day = next(
            (day for n in range(62) if (day := today + timedelta(days=n)).day == said.month_day), None
        )
    elif said.weekday is not None:
        ahead = (said.weekday - today.weekday()) % 7
        if said.next_week:  # the one in the week that begins on Monday
            ahead = 7 - today.weekday() + said.weekday
        if said.rule == "FREQ=WEEKLY":
            said.by_day = [said.weekday]
            said.rule += f";BYDAY={DAYS[said.weekday]}"
        else:
            said.day = today + timedelta(days=ahead)
    elif said.next_week:
        said.day = today + timedelta(days=7)


def _clock(said: _Said) -> None:
    for i, word in enumerate(said.words):
        before, then = said.at(i - 1), said.at(i + 1)
        if word.kind in ("am", "pm", "part"):
            said.parts.append(word.value or word.kind)
        if word.kind == "part" and said.part is not None:
            said.use(i)  # the first one counts; a contradiction is found later
        elif word.kind == "part":
            if word.value == "night" and before.kind == "half":  # aadhi raat
                said.clock, before.used = (12, 0), True
            said.part = word.value
            said.use(i)
        elif word.kind in ("am", "pm"):
            said.part = word.kind
            said.use(i)
        elif word.kind in ("noon", "midnight"):
            said.part, said.clock = ("noon" if word.kind == "noon" else "night"), (12, 0)
            said.use(i)
        elif word.kind in ("same", "this") and then.kind == "time":
            said.same_time = True
            said.use(i, 2)
    if said.clock is not None or said.same_time:
        return
    for i, word in enumerate(said.words):
        if word.used or not (found := _clock_at(said, i)):
            continue
        hour, minute, count = found
        end = i + count + (said.at(i + count).kind in ("oclock", "am", "pm"))
        if said.at(end).kind == "not" and (better := _clock_at(said, end + 1)):
            said.use(i, end + 1 - i)  # "7 baje nahi 8 baje"
            i, word, (hour, minute, count) = end + 1, said.at(end + 1), better
        said.clock = hour, minute
        said.exact = hour > 12 or hour == 0 or (word.kind == "clock" and word.raw.startswith("0"))
        said.use(i, count)
        if said.at(i + count).kind == "oclock":
            said.use(i + count)
        if said.at(i - 1).kind == "at":
            said.use(i - 1)
        return


def _clock_at(said: _Said, i: int) -> tuple[int, int, int] | None:
    """``(hour, minute, words)`` of a time of day beginning here."""
    word, then, third = said.at(i), said.at(i + 1), said.at(i + 2)

    def off(hour: int, minutes: int, count: int) -> tuple[int, int, int]:
        total = hour * 60 + minutes
        return total // 60 or 12, total % 60, count

    if word.kind == "plus" and then.kind == "number" and 1 <= then.value <= 12:  # sadhe saat
        return off(then.value, word.value, 2)
    if word.kind == "fixed" and (then.kind == "oclock" or said.part):  # dhai baje
        return off(0, word.value, 1)
    if word.kind in ("half", "quarter", "number") and then.kind in ("past", "to") and (
        third.kind == "number" and 1 <= third.value <= 12
    ):
        minutes = {"half": 30, "quarter": 15}.get(word.kind, word.value)
        return off(third.value, minutes if then.kind == "past" else -minutes, 3)
    if word.kind == "clock":
        return (*word.value, 1)
    if word.kind != "number" or word.value > 23:
        return None
    if then.kind in ("past_hour", "oclock"):
        more = i + 3 if third.kind in ("on", "and") else i + 2  # saat baj kar bees minute
        if said.at(more).kind == "number" and said.at(more + 1).kind == "unit" and said.at(more + 1).value == 1:
            return word.value, said.at(more).value % 60, more + 2 - i
        return word.value, 0, 2
    if then.kind == "number" and 10 <= then.value < 60 and not third.kind == "unit":
        return word.value, then.value, 2  # seven thirty
    if then.kind == "unit" or then.kind == "month_name":
        return None
    placed = said.day is not None or said.rule or said.part
    if said.at(i - 1).kind == "at" or then.kind in ("am", "pm") or len(said.words) == 1 or (
        placed and (then.kind != "other" or said.at(i - 1).used)
    ):
        return word.value, 0, 1
    return None


_NUMERIC = ("number", "ordinal", "decimal", "clock", "date", "plus", "fixed", "quarter")
_BEFORE_NOON, _AFTER_NOON = {"am", "morning", "night"}, {"pm", "noon", "evening", "night"}


def _leaves_a_length(said: _Said, i: int) -> bool:
    """Whether "an hour" at ``i`` was understood by no rule. "A day" or "a week" may be a figure of speech."""
    length = _amount(said, i)
    return length is not None and (said.at(i).kind != "a" or length[0] < 1440)


def _contradicts(said: _Said) -> bool:
    """Whether a second time, or a part of one, was said that no rule has used."""
    words = said.words
    parts = set(said.parts)
    if not (parts <= _BEFORE_NOON or parts <= _AFTER_NOON):
        return True
    named = {d for d in said.days if d.isdigit()}, {d for d in said.days if not d.isdigit()}
    if any(len(days) > 1 for days in named):
        return True
    if said.weekday is not None and said.day is not None and said.day.weekday() != said.weekday:
        return True
    # "7 or 8 baje", "8 baje, not 7"
    choice = any(word.kind in ("not", "or") for word in words)
    for i, word in enumerate(words):
        if word.kind in ("clock", "date") and said.at(i + 1).kind == "unit":
            return True  # "2-3 hours"
        if word.used:
            continue
        if word.kind in ("clock", "oclock", "past_hour") or _leaves_a_length(said, i):
            return True
        beside = any(near.used and near.kind in _NUMERIC for near in (said.at(i - 1), said.at(i + 1)))
        if word.kind in _NUMERIC and (choice or beside or said.at(i + 1).kind in ("unit", "oclock")):
            return True
    if said.away is not None and said.away % 1440:
        # "In an hour" is a whole answer: what else is said about time is against it.
        rest = (*_NUMERIC, "half", "unit", "part", "am", "pm", "weekday", "tonight", "month_name")
        return any(w.kind in rest for w in words if not w.used) or bool({*said.days} - {"0"})
    return False


def _resolve(hour: int, part: str | None) -> tuple[int, int]:
    """``(hour of 24, days later)``: one o'clock at night is the next day's."""
    if hour > 12 or hour == 0:
        return hour, 0
    if part == "am":
        return hour % 12, 0
    if part == "pm" or part == "evening":
        return hour % 12 + 12, 0
    if part == "noon":
        return (hour if hour >= 10 else hour + 12), 0
    if part == "night":
        return (hour + 12, 0) if 6 <= hour < 12 else (hour % 12, 1)
    return hour, 0


def parse_time(text: str, *, now: datetime, timezone: str) -> ParsedTime | None:
    """``kal subah saat baje``, ``in 20 minutes``, ``next Friday 5pm``.

    Between 00:00 and 04:00 in ``timezone``, "kal subah" is the morning that is
    about to come (finding 19).
    """
    zone = ZoneInfo(timezone)
    local = now.astimezone(zone)
    text = _normal(text).translate(_DIGITS)
    said = _Said(_leave_out_counts(_words(text)))
    _durations(said)
    _habits(said)
    _days(said, local.date())
    whole_days = said.away is not None and said.away > 0 and said.away % 1440 == 0
    stated = None
    if said.away is None or whole_days:
        _clock(said)
    elif said.away > 0:
        stated = _stated(said, now, local)
    used = [word for word in said.words if word.used]
    if said.broken or not used or _contradicts(said):
        return None

    if said.away is not None and not whole_days:
        if said.away <= 0:
            return None
        at: datetime | None = stated or (now + timedelta(minutes=said.away)).astimezone(zone)
        assert at is not None
        if at.second or at.microsecond:  # a whole minute is easier to say
            at = at.replace(second=0, microsecond=0) + timedelta(minutes=1)
        ambiguous = False
    else:
        if whole_days:
            said.day = local.date() + timedelta(days=(said.away or 0) // 1440)
            said.today = said.tomorrow = False
        at, ambiguous = _combine(said, local)
    if at is None:
        return None
    # Through UTC, so that a time the clocks jump over becomes a real one.
    at = at.astimezone(UTC).astimezone(zone)
    if not now < at <= now + MAX_AWAY:
        return None
    return ParsedTime(at, said.rule, ambiguous, text[used[0].start : used[-1].end])


#: "In three minutes, around 12:53": the two are the same if they are no further apart.
_SAME_MINUTES, _SAME_SHARE = 5, 0.1


def _stated(said: _Said, now: datetime, local: datetime) -> datetime | None:
    """The time of day said along with a length of time, if they agree. Else it stays unused, a contradiction."""
    before, parts = [word.used for word in said.words], list(said.parts)
    _clock(said)
    if said.clock is not None and not said.same_time:
        hour, minute = said.clock
        first, _ = _resolve(hour, said.part)
        hours = {first} if said.exact or said.part else {first, (first + 12) % 24}
        due = now + timedelta(minutes=said.away or 0)
        near = [
            datetime.combine(local.date() + timedelta(days=day), time(h, minute), tzinfo=local.tzinfo)
            for day in (0, 1) for h in hours
        ]
        at = min(near, key=lambda one: abs(one - due))
        if at > now and abs(at - due) <= timedelta(minutes=max(_SAME_MINUTES, (said.away or 0) * _SAME_SHARE)):
            return at
    for word, used in zip(said.words, before, strict=True):
        word.used = used
    said.parts = parts
    return None


#: Words that say when. The others ("at", "in") only show which number is what.
_MEANS = frozenset(
    "number clock decimal date ordinal weekday month_name month day tonight part noon midnight am pm half quarter "
    "plus fixed unit habit daily weekdays weekends every".split()
)


def meaning(text: str) -> frozenset[tuple[str, Any]]:
    """The time words of ``text`` by what they mean, lengths of time as one, so "12:53" is "twelve fifty three"."""
    found: set[tuple[str, Any]] = set()
    said = _Said(_leave_out_counts(_words(_normal(text).translate(_DIGITS))))
    for i, word in enumerate(said.words):
        if word.used:
            continue
        # Kept as one, or the 2 of "2 tablets" would make "in 2 minutes" of "in 5 minutes".
        if length := _amount(said, i):
            found.add(("length", length[0]))
            said.use(i, length[1])
        elif word.kind == "clock":
            found |= {("number", part) for part in word.value if part or word.value == (0, 0)}
        elif word.kind in _MEANS:
            found.add(("number" if word.kind == "ordinal" else word.kind, word.value))
    return frozenset(found)


def is_only_a_time(text: str) -> bool:
    """Nothing else is in it: "5 baje", "okay, ten minutes"."""
    words = _words(_normal(text).translate(_DIGITS))
    return bool(words) and all(word.kind != "other" or word.raw in _ROUGHLY for word in words)


def _combine(said: _Said, local: datetime) -> tuple[datetime | None, bool]:
    """The day and the time of day as one, and whether it is unclear."""
    today = local.date()
    later, ambiguous = 0, False
    if said.same_time:
        clock = time(local.hour, local.minute)
    elif said.clock is None:
        if said.day is None and said.part is None and said.rule is None:
            return None, False
        clock, ambiguous = time(_USUAL.get(said.part or "", 9)), True
    else:
        hour, minute = said.clock
        ambiguous = said.part is None and not said.exact and hour < 12
        hour, later = _resolve(hour, said.part)
        clock = time(hour, minute)

    day = said.day
    small_hours = local.hour < SMALL_HOURS
    if said.tomorrow and small_hours and SMALL_HOURS <= clock.hour < 12:
        day = today
    if later and small_hours and day in (None, today) and clock > local.time():
        later = 0  # at half past midnight, "at two tonight" is today

    def on(d: date) -> datetime:
        return datetime.combine(d + timedelta(days=later), clock, tzinfo=local.tzinfo)

    if said.rule and (day is None or said.month_day):
        first = day or today
        for d in (first + timedelta(days=n) for n in range(62)):
            fits = d.day == said.month_day if said.month_day else not said.by_day or d.weekday() in said.by_day
            if fits and on(d) > local:
                if later and said.by_day:  # "every Monday night at one" rings on Tuesday
                    said.rule = "FREQ=WEEKLY;BYDAY=" + _by_day([(x + later) % 7 for x in said.by_day])
                return on(d), ambiguous
        return None, False
    if day is None:
        at = on(today)
        if ambiguous and said.clock is not None:  # the next seven o'clock, morning or evening
            choices = (at, at + timedelta(hours=12), on(today + timedelta(days=1)))
            return next(c for c in choices if c > local), True
        return (at if at > local else on(today + timedelta(days=1))), ambiguous

    at = on(day)
    if at > local:
        return at, ambiguous
    evening = at + timedelta(hours=12)
    if ambiguous and said.clock is not None and evening > local:
        return evening, not said.today  # only one seven o'clock is left today
    if said.weekday is not None:
        return at + timedelta(days=7), ambiguous
    if said.month_day and not said.rule:  # the 16th, and this one has passed
        months = (day + timedelta(days=n) for n in range(1, 63))
        return next((on(d) for d in months if d.day == said.month_day), None), ambiguous
    if said.today:
        return on(day + timedelta(days=1)), True  # "today" at a time that has passed
    return None, False


# -- read-back ----------------------------------------------------------------

_DAY_EN = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
_DAY_HI = ("Somvaar", "Mangalvaar", "Budhvaar", "Guruvaar", "Shukravaar", "Shanivaar", "Ravivaar")
_MONTH = (
    "January", "February", "March", "April", "May", "June", "July", "August", "September", "October",
    "November", "December",
)
#: Not said: nearly everybody is in it.
HOME_ZONE = "Asia/Kolkata"


def spoken(at: datetime, *, language: str) -> str:
    """The read-back, always absolute: weekday, date, time, and the zone when it
    is not India's. ``at`` is in the user's zone. Hindi is in Latin letters, like
    the question that follows it."""
    zone = getattr(at.tzinfo, "key", None)
    place = "" if zone in (None, HOME_ZONE) else zone.rpartition("/")[2].replace("_", " ")
    if not language.lower().startswith("hi"):
        clock = f"{at.hour % 12 or 12}:{at.minute:02d} {'am' if at.hour < 12 else 'pm'}"
        said = f"{_DAY_EN[at.weekday()]}, {at.day} {_MONTH[at.month - 1]}, {clock}"
        return f"{said}, {place} time" if place else said

    hour, minute = at.hour % 12 or 12, at.minute
    part = (
        "raat" if at.hour < SMALL_HOURS or at.hour >= 20
        else "subah" if at.hour < 12 else "dopahar" if at.hour < 16 else "shaam"
    )
    if (hour, minute) in ((1, 30), (2, 30)):
        clock = f"{'dedh' if hour == 1 else 'dhai'} baje"
    elif minute == 45:
        clock = f"paune {hour % 12 + 1} baje"
    elif minute in (0, 15, 30):
        clock = {0: "", 15: "sawa ", 30: "saadhe "}[minute] + f"{hour} baje"
    else:
        clock = f"{hour} baj kar {minute} minute"
    said = f"{_DAY_HI[at.weekday()]}, {at.day} {_MONTH[at.month - 1]}, {part} {clock}"
    if at.hour < SMALL_HOURS:  # to most people this still belongs to the day before
        said += f", yaani {_DAY_HI[at.weekday() - 1]} ki raat ke baad"
    return f"{said}, {place} ke samay se" if place else said


def spoken_rule(rule: str, *, language: str) -> str:
    """How often, for a rule that :func:`parse_time` made: ``every day``, ``har Somvaar``."""
    hindi = language.lower().startswith("hi")
    parts = dict(part.split("=", 1) for part in rule.split(";") if "=" in part)
    if days := [DAYS.index(day) for day in parts.get("BYDAY", "").split(",") if day in DAYS]:
        names = [(_DAY_HI if hindi else _DAY_EN)[day] for day in days]
        said = names[-1]
        if names[:-1]:
            said = f"{', '.join(names[:-1])} {'aur' if hindi else 'and'} {said}"
        return f"{'har' if hindi else 'every'} {said}"
    english, hindi_word = {"WEEKLY": ("week", "hafte"), "MONTHLY": ("month", "mahine")}.get(
        parts.get("FREQ", ""), ("day", "din")
    )
    interval = int(parts.get("INTERVAL", 1))
    if hindi:
        return f"har {interval} {hindi_word}" if interval > 1 else f"har {hindi_word}"
    return f"every {interval} {english}s" if interval > 1 else f"every {english}"
