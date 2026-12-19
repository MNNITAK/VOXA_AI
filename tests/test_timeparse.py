"""Times as people say them: Hindi, English and Hinglish (ARCHITECTURE §11.1 P3)."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from core.nlp.timeparse import parse_time, spoken, spoken_rule

IST = ZoneInfo("Asia/Kolkata")
#: A Wednesday, ten past three in the afternoon.
NOW = datetime(2026, 12, 16, 15, 10, tzinfo=IST)
MIDNIGHT = datetime(2026, 12, 16, 0, 30, tzinfo=IST)
WORKDAYS = "FREQ=WEEKLY;BYDAY=MO,TU,WE,TH,FR"

#: (phrase, time in IST, recurrence). Said at NOW, and not ambiguous.
CLEAR = [
    # English
    ("tomorrow at 7 am", "12-17 07:00", None),
    ("tomorrow morning at seven", "12-17 07:00", None),
    ("tomorrow 7:30 pm", "12-17 19:30", None),
    ("today at 5 pm", "12-16 17:00", None),
    ("today at 5", "12-16 17:00", None),  # five in the morning has passed
    ("in 20 minutes", "12-16 15:30", None),
    ("in twenty five minutes", "12-16 15:35", None),
    ("after 2 hours", "12-16 17:10", None),
    ("in an hour", "12-16 16:10", None),
    ("in half an hour", "12-16 15:40", None),
    ("two hours from now", "12-16 17:10", None),
    ("in 1 hour and 15 minutes", "12-16 16:25", None),
    ("in two and a half hours", "12-16 17:40", None),
    ("in an hour and a half", "12-16 16:40", None),
    ("in one hour and a half", "12-16 16:40", None),
    ("in two hours and a quarter", "12-16 17:25", None),
    ("in one and a half hours", "12-16 16:40", None),
    ("in 1.5 hours", "12-16 16:40", None),
    ("7 pm no 8 pm", "12-16 20:00", None),
    ("friday 18 december at 5 pm", "12-18 17:00", None),
    ("10 minutes later", "12-16 15:20", None),
    ("next Friday 5pm", "12-25 17:00", None),
    ("this friday at 5 p.m.", "12-18 17:00", None),
    ("friday 5pm", "12-18 17:00", None),
    ("on Monday at 9:15 in the morning", "12-21 09:15", None),
    ("wednesday 4 pm", "12-16 16:00", None),  # later today
    ("wednesday 10 am", "12-23 10:00", None),  # this one has passed
    ("day after tomorrow at 6 pm", "12-18 18:00", None),
    ("the day after tomorrow, 11 in the morning", "12-18 11:00", None),
    ("25 december at 8 am", "12-25 08:00", None),
    ("December 25th, 8:30 am", "12-25 08:30", None),
    ("on the 20th at 10 am", "12-20 10:00", None),
    ("on the 16th at 10 am", "2027-01-16 10:00", None),
    ("5th of January 9 pm", "2027-01-05 21:00", None),
    ("20/12 at 18:45", "12-20 18:45", None),
    ("half past six in the evening", "12-16 18:30", None),
    ("quarter to eight tonight", "12-16 19:45", None),
    ("quarter past 9 pm", "12-16 21:15", None),
    ("tonight at 10", "12-16 22:00", None),
    ("at midnight", "12-17 00:00", None),
    ("tomorrow at noon", "12-17 12:00", None),
    ("seven thirty pm", "12-16 19:30", None),
    ("at 21:00", "12-16 21:00", None),
    ("7 am", "12-17 07:00", None),
    ("in 3 days at 4 pm", "12-19 16:00", None),
    ("same time tomorrow", "12-17 15:10", None),
    ("every day at 6 am", "12-17 06:00", "FREQ=DAILY"),
    ("daily at 9 pm", "12-16 21:00", "FREQ=DAILY"),
    ("every morning at 7", "12-17 07:00", "FREQ=DAILY"),
    ("every Monday at 8 am", "12-21 08:00", "FREQ=WEEKLY;BYDAY=MO"),
    ("every monday and thursday at 8 am", "12-17 08:00", "FREQ=WEEKLY;BYDAY=MO,TH"),
    ("on weekdays at 7:15 am", "12-17 07:15", WORKDAYS),
    ("monday to friday 7 am", "12-17 07:00", WORKDAYS),
    ("Sundays at 10 am", "12-20 10:00", "FREQ=WEEKLY;BYDAY=SU"),
    ("every month on the 5th at 10 am", "2027-01-05 10:00", "FREQ=MONTHLY;BYMONTHDAY=5"),
    # Hinglish
    ("kal subah saat baje", "12-17 07:00", None),
    ("kal subah 7 baje", "12-17 07:00", None),
    ("subah 6 baje", "12-17 06:00", None),
    ("kal subah sadhe saat baje", "12-17 07:30", None),
    ("kal subah sawa aath baje", "12-17 08:15", None),
    ("shaam ko paune chhe baje", "12-16 17:45", None),
    ("aaj shaam 6 baje", "12-16 18:00", None),
    ("aaj raat 10 baje", "12-16 22:00", None),
    ("aaj raat 12 baje", "12-17 00:00", None),
    ("raat ko 2 baje", "12-17 02:00", None),
    ("kal dopahar 2 baje", "12-17 14:00", None),
    ("kal dopahar dhai baje", "12-17 14:30", None),
    ("dopahar dedh baje", "12-17 13:30", None),
    ("parso subah 9 baje", "12-18 09:00", None),
    ("20 minute baad", "12-16 15:30", None),
    ("bees minute mein", "12-16 15:30", None),
    ("aadhe ghante mein", "12-16 15:40", None),
    ("ek ghante baad", "12-16 16:10", None),
    ("dedh ghante baad", "12-16 16:40", None),
    ("dhai ghante me", "12-16 17:40", None),
    ("sadhe teen ghante baad", "12-16 18:40", None),
    ("ek ghanta bees minute baad", "12-16 16:30", None),
    ("dedh ghanta", "12-16 16:40", None),
    ("dhai ghante", "12-16 17:40", None),
    ("saadhe teen ghante", "12-16 18:40", None),
    ("ek ghanta aur aadha baad", "12-16 16:40", None),
    ("kal subah 7 baje nahi 8 baje", "12-17 08:00", None),
    ("subah 11 baje, din mein", "12-17 11:00", None),
    ("do din baad subah 8 baje", "12-18 08:00", None),
    ("ek hafte baad shaam 5 baje", "12-23 17:00", None),
    ("shukravaar ko subah 10 baje", "12-18 10:00", None),
    ("somwar shaam 4 baje", "12-21 16:00", None),
    ("agle somvar subah 9 baje", "12-21 09:00", None),
    ("itwar ko dopahar 12 baje", "12-20 12:00", None),
    ("25 tarikh ko subah 8 baje", "12-25 08:00", None),
    ("pachees december ko shaam saat baje", "12-25 19:00", None),
    ("agle mahine ki 5 tarikh ko subah 10 baje", "2027-01-05 10:00", None),
    ("aaj 7 baje", "12-16 19:00", None),
    ("kal 7 pm ko", "12-17 19:00", None),
    ("kal subah 7 baj kar 20 minute", "12-17 07:20", None),
    ("shaam 6 bajke 10 minute pe", "12-16 18:10", None),
    ("kal isi time", "12-17 15:10", None),
    ("roz subah 6 baje", "12-17 06:00", "FREQ=DAILY"),
    ("har din raat 9 baje", "12-16 21:00", "FREQ=DAILY"),
    ("har somvaar subah 8 baje", "12-21 08:00", "FREQ=WEEKLY;BYDAY=MO"),
    ("somvaar se shukravaar subah 7 baje", "12-17 07:00", WORKDAYS),
    ("har mahine ki 1 tarikh ko subah 10 baje", "2027-01-01 10:00", "FREQ=MONTHLY;BYMONTHDAY=1"),
    ("mujhe kal subah 5 baje uthana", "12-17 05:00", None),
    ("kal evening 5 baje", "12-17 17:00", None),
    # Hindi
    ("कल सुबह सात बजे", "12-17 07:00", None),
    ("कल सुबह ७ बजे", "12-17 07:00", None),
    ("कल सुबह साढ़े सात बजे", "12-17 07:30", None),
    ("आज शाम छह बजे", "12-16 18:00", None),
    ("आज रात ग्यारह बजे", "12-16 23:00", None),
    ("साढ़े तीन घंटे बाद", "12-16 18:40", None),
    ("कल सुबह सात बजे नहीं आठ बजे", "12-17 08:00", None),
    ("परसों दोपहर दो बजे", "12-18 14:00", None),
    ("बीस मिनट बाद", "12-16 15:30", None),
    ("आधे घंटे में", "12-16 15:40", None),
    ("डेढ़ घंटे बाद", "12-16 16:40", None),
    ("शुक्रवार को सुबह दस बजे", "12-18 10:00", None),
    ("25 दिसंबर को सुबह 8 बजे", "12-25 08:00", None),
    ("हर रोज़ सुबह छह बजे", "12-17 06:00", "FREQ=DAILY"),
    ("हर सोमवार शाम पाँच बजे", "12-21 17:00", "FREQ=WEEKLY;BYDAY=MO"),
    ("दोपहर ढाई बजे", "12-17 14:30", None),
    ("सुबह पौने नौ बजे।", "12-17 08:45", None),
]


def _at(expected: str) -> datetime:
    full = expected if len(expected) > 11 else f"2026-{expected}"
    return datetime.strptime(full, "%Y-%m-%d %H:%M").replace(tzinfo=IST)


def _read(phrase: str, now: datetime = NOW):
    return parse_time(phrase, now=now, timezone="Asia/Kolkata")


def test_there_are_a_hundred_phrases():
    assert len({phrase for phrase, *_ in CLEAR}) >= 100


@pytest.mark.parametrize("phrase,expected,rule", CLEAR, ids=[c[0] for c in CLEAR])
def test_clear_phrases(phrase, expected, rule):
    found = _read(phrase)
    assert found is not None
    assert (found.at, found.recurrence, found.ambiguous) == (_at(expected), rule, False)


@pytest.mark.parametrize("phrase,expected", [
    ("kal subah", "12-17 08:00"),  # no hour
    ("tomorrow", "12-17 09:00"),
    ("कल शाम", "12-17 18:00"),
    ("next week", "12-23 09:00"),
    ("kal 7 baje", "12-17 07:00"),  # morning or evening
    ("tomorrow at 5", "12-17 05:00"),
    ("7 baje", "12-16 19:00"),
    ("aaj subah 7 baje", "12-17 07:00"),  # has passed
    ("har din", "12-17 09:00"),
])
def test_unclear_phrases_say_so(phrase, expected):
    found = _read(phrase)
    assert found is not None and (found.at, found.ambiguous) == (_at(expected), True)


@pytest.mark.parametrize("phrase", [
    "", "milk", "doodh lana hai", "jaldi", "every hour", "har ghante", "every 10 minutes", "31 february 5 pm",
    "45/13 at 7 am", "2020-01-01 at 7 am", "every month at 7 am", "in 0 minutes", "दूध लाना", "call 9876543210",
    # only part of it is understood
    "in an hour and a bit", "in an hour and 20", "in 2-3 hours", "5-10 minute baad", "2 3 ghante baad",
    "an hour before 5 pm", "in 2.30 hours", "10 minute nahi 20 minute baad", "tomorrow in 20 minutes",
    "in an hour at 5 pm",
    # two times, and no telling which
    "kal subah 7 ya 8 baje", "7 baje ya 8 baje", "kal 5-6 baje", "subah 7 baje shaam 8 baje", "7 am or 7 pm",
    "8 baje, 7 baje nahi", "kal ya parso subah 7 baje", "monday or tuesday at 7 am", "kal subah 5 6 baje",
    "friday 19 december 5 pm",
])
def test_what_is_no_time_is_none(phrase):
    assert _read(phrase) is None


@pytest.mark.parametrize("phrase,expected", [
    ("kal subah 7 baje", "12-16 07:00"),
    ("कल सुबह सात बजे", "12-16 07:00"),
    ("tomorrow morning at 7", "12-16 07:00"),
    ("tomorrow 7 am", "12-16 07:00"),
    ("kal shaam 7 baje", "12-17 19:00"),
    ("parso subah 7 baje", "12-18 07:00"),
    ("aaj subah 7 baje", "12-16 07:00"),
    ("aaj raat 2 baje", "12-16 02:00"),
    ("aaj raat 10 baje", "12-16 22:00"),
    ("raat 12 baje", "12-17 00:00"),
])
def test_just_after_midnight(phrase, expected):
    found = _read(phrase, MIDNIGHT)
    assert found is not None and (found.at, found.ambiguous) == (_at(expected), False)


def test_kal_subah_changes_meaning_at_four():
    days = [
        _read("kal subah", datetime(2026, 12, 16, *clock, tzinfo=IST)).at.day
        for clock in ((0, 30), (3, 59), (4, 0), (23, 59))
    ]
    assert days == [16, 16, 17, 17]


def test_the_time_is_the_callers_and_not_the_servers():
    found = parse_time("tomorrow 7 am", now=NOW.astimezone(ZoneInfo("UTC")), timezone="America/New_York")
    assert found.at == datetime(2026, 12, 17, 7, tzinfo=ZoneInfo("America/New_York"))
    assert "New York time" in spoken(found.at, language="en")


def test_the_rest_is_the_subject():
    assert _read("Doodh lana kal subah 7 baje yaad dilana").matched == "kal subah 7 baje"


@pytest.mark.parametrize("at,english,hindi", [
    ((2026, 12, 18, 7, 0), "Friday, 18 December, 7:00 am", "Shukravaar, 18 December, subah 7 baje"),
    ((2026, 12, 18, 19, 30), "Friday, 18 December, 7:30 pm", "Shukravaar, 18 December, shaam saadhe 7 baje"),
    ((2026, 12, 18, 12, 45), "Friday, 18 December, 12:45 pm", "Shukravaar, 18 December, dopahar paune 1 baje"),
    ((2026, 12, 18, 14, 30), "Friday, 18 December, 2:30 pm", "Shukravaar, 18 December, dopahar dhai baje"),
    ((2026, 12, 18, 21, 20), "Friday, 18 December, 9:20 pm", "Shukravaar, 18 December, raat 9 baj kar 20 minute"),
    ((2026, 12, 19, 0, 0), "Saturday, 19 December, 12:00 am",
     "Shanivaar, 19 December, raat 12 baje, yaani Shukravaar ki raat ke baad"),
])
def test_the_readback_is_absolute(at, english, hindi):
    when = datetime(*at, tzinfo=IST)
    assert (spoken(when, language="en-IN"), spoken(when, language="hi-IN")) == (english, hindi)


def test_how_often_is_said_too():
    assert spoken_rule("FREQ=DAILY", language="en") == "every day"
    assert spoken_rule("FREQ=WEEKLY;BYDAY=MO,TH", language="en") == "every Monday and Thursday"
    assert spoken_rule("FREQ=WEEKLY;BYDAY=MO", language="hi-IN") == "har Somvaar"
    assert spoken_rule("FREQ=DAILY;INTERVAL=2", language="hi") == "har 2 din"
