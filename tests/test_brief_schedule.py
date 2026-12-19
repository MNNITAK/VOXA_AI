"""Recurrence, windows and backoff (ARCHITECTURE §5.5)."""

from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from time import monotonic
from zoneinfo import ZoneInfo

import pytest

from core.briefs.contract import RetryPolicy
from core.briefs.schedule import into_window, next_occurrence, occurrences_after, parse_window, retry_delay

IST = "Asia/Kolkata"
NY = "America/New_York"


def at(zone: str, *parts: int) -> datetime:
    return datetime(*parts, tzinfo=ZoneInfo(zone))


def occurrences(rule: str, start: datetime, tz: str, limit: int = 10) -> list[str]:
    found, after = [], None
    while len(found) < limit and (after := next_occurrence(rule, start=start, tz=tz, after=after)):
        found.append(after.astimezone(ZoneInfo(tz)).strftime("%m-%d %H:%M"))
    return found


def test_a_wall_clock_time_survives_the_clocks_changing():
    """8 March 2026: 02:00 becomes 03:00 in New York. 1 November: 02:00 becomes 01:00."""
    spring = at(NY, 2026, 3, 7, 7, 0)
    assert occurrences("FREQ=DAILY;COUNT=3", spring, NY) == ["03-07 07:00", "03-08 07:00", "03-09 07:00"]
    first, second = (next_occurrence("FREQ=DAILY", start=spring, tz=NY, after=a) for a in (None, spring))
    assert second - first == timedelta(hours=23)


def test_a_skipped_time_rings_once_and_a_repeated_one_does_not_ring_twice():
    assert occurrences("FREQ=DAILY;COUNT=3", at(NY, 2026, 3, 7, 2, 30), NY) == [
        "03-07 02:30", "03-08 03:30", "03-09 02:30",
    ]
    assert occurrences("FREQ=DAILY;COUNT=3", at(NY, 2026, 10, 31, 1, 30), NY) == [
        "10-31 01:30", "11-01 01:30", "11-02 01:30",
    ]
    # Asked again in the second 01:15, after the first 01:30 has rung.
    again = datetime(2026, 11, 1, 1, 15, tzinfo=ZoneInfo(NY), fold=1)
    after = next_occurrence("FREQ=DAILY", start=at(NY, 2026, 10, 31, 1, 30), tz=NY, after=again)
    assert after == at(NY, 2026, 11, 2, 1, 30)


def test_the_day_is_the_local_day():
    """Monday 04:00 in India is still Sunday in UTC."""
    start = at(IST, 2026, 1, 5, 4, 0)
    assert start.astimezone(timezone.utc).weekday() == 6
    assert occurrences("RRULE:FREQ=WEEKLY;BYDAY=MO", start, IST, 2) == ["01-05 04:00", "01-12 04:00"]


def test_leap_days_and_weekdays_stay_where_they_are():
    start = at(IST, 2024, 2, 29, 7, 0)
    assert next_occurrence("FREQ=YEARLY", start=start, tz=IST, after=start) == at(IST, 2028, 2, 29, 7, 0)
    assert occurrences("FREQ=MONTHLY;BYDAY=-1FR;COUNT=2", at(IST, 2026, 1, 1, 7, 0), IST) == [
        "01-30 07:00", "02-27 07:00",
    ]
    assert occurrences("FREQ=WEEKLY;INTERVAL=2;BYDAY=SU,MO;WKST=SU;COUNT=3", at(IST, 2026, 1, 4, 7, 0), IST) == [
        "01-04 07:00", "01-05 07:00", "01-18 07:00",
    ]


@pytest.mark.parametrize(
    "until,last",
    [("20260103", "01-03 07:00"), ("20260103T013000Z", "01-03 07:00"), ("20260103T012959Z", "01-02 07:00")],
)
def test_until_is_inclusive_and_may_be_in_utc(until, last):
    assert occurrences(f"FREQ=DAILY;UNTIL={until}", at(IST, 2026, 1, 1, 7, 0), IST)[-1] == last


@pytest.mark.parametrize(
    "rule", ["", "every day", "FREQ=SECONDLY", "FREQ=MINUTELY", "FREQ=DAILY;BYSECOND=1,2", "FREQ=DAILY;UNTIL=soon",
             "FREQ=DAILY\nRRULE:FREQ=WEEKLY", "FREQ=DAILY;NOPE=1", "DTSTART:20260101T000000", "FREQ=DAILY;COUNT=x",
             "FREQ=DAILY;INTERVAL=0", "FREQ=DAILY;INTERVAL=+0", "FREQ=DAILY;INTERVAL=00", "FREQ=DAILY;INTERVAL=-1",
             "FREQ=DAILY;INTERVAL=+1", "FREQ=DAILY;INTERVAL=1,2", "FREQ=DAILY;INTERVAL=99999999999",
             "FREQ=DAILY;COUNT=0", "FREQ=DAILY;COUNT=+3", "FREQ=DAILY;INTERVAL=2;INTERVAL=1", "FREQ=DAILY;BYEASTER=1",
             "FREQ=DAILY;BYHOUR=24", "FREQ=WEEKLY;BYDAY=1MO", "FREQ=MONTHLY;BYDAY=6MO", "FREQ=MONTHLY;BYDAY=0MO",
             "FREQ=MONTHLY;BYMONTHDAY=0", "FREQ=DAILY;BYMONTH=13", "FREQ=DAILY;BYHOUR=7,", "FREQ=DAILY;WKST=MO,TU",
             "FREQ=HOURLY;BYMINUTE=0,30"],
)
def test_bad_rules_are_refused(rule):
    with pytest.raises(ValueError):
        next_occurrence(rule, start=at(IST, 2026, 1, 1, 7, 0), tz=IST)


@pytest.mark.parametrize(
    "rule", ["FREQ=HOURLY;BYMONTH=2;BYMONTHDAY=31", "FREQ=DAILY;BYMONTH=2;BYMONTHDAY=30;COUNT=3",
             "FREQ=HOURLY;INTERVAL=7;BYMONTH=2;BYMONTHDAY=31", "FREQ=DAILY;BYMONTH=2;BYYEARDAY=300",
             "FREQ=MONTHLY;BYDAY=MO;BYSETPOS=9", "FREQ=YEARLY;BYWEEKNO=30;BYMONTH=2", "FREQ=WEEKLY;BYDAY=MO;BYSETPOS=2"],
)
def test_a_rule_that_never_matches_ends_soon(rule):
    began = monotonic()
    assert next_occurrence(rule, start=at(IST, 2026, 1, 1, 7, 0), tz=IST) is None
    assert monotonic() - began < 1


def test_an_old_start_is_cheap_to_read_or_refused():
    start, now = at(IST, 2021, 1, 2, 7, 0), at(IST, 2026, 1, 1, 7, 0)
    began = monotonic()
    assert next_occurrence("FREQ=HOURLY", start=start, tz=IST, after=now) == now + timedelta(hours=1)
    assert len(list(occurrences_after("FREQ=HOURLY", start=start, tz=IST, after=start, until=now))) == 43800
    assert monotonic() - began < 2


def test_bad_starts_are_refused():
    start = at(IST, 2026, 1, 1, 7, 0)
    with pytest.raises(ValueError, match="too long ago"):
        next_occurrence("FREQ=HOURLY", start=at(IST, 1, 1, 2, 0, 0), tz=IST, after=start)
    with pytest.raises(ValueError, match="time zone"):
        next_occurrence("FREQ=DAILY", start=start, tz="Mars/Base")


@pytest.mark.parametrize(
    "window,now,opens",
    [
        ("09:00-21:00", (10, 12, 0), None),
        ("09:00-21:00", (10, 8, 59), (10, 9, 0)),
        ("09:00-21:00", (10, 21, 0), (11, 9, 0)),
        ("22:00-06:00", (10, 23, 0), None),
        ("22:00-06:00", (10, 5, 59), None),
        ("22:00-06:00", (10, 6, 0), (10, 22, 0)),
        ("00:00-00:00", (10, 3, 0), None),
    ],
)
def test_windows(window, now, opens):
    moment = at(IST, 2026, 1, *now)
    expected = at(IST, 2026, 1, *opens) if opens else moment
    assert into_window(moment, *parse_window(window), IST) == expected


def test_backoff_repeats_its_last_step():
    policy = RetryPolicy(backoff_s=[60, 300])
    assert [retry_delay(policy, n).total_seconds() for n in (1, 2, 3, 9)] == [60, 300, 300, 300]
    assert retry_delay(RetryPolicy(backoff_s=[]), 1).total_seconds() == 900
    assert parse_window("09:00-21:00") == (time(9), time(21))
