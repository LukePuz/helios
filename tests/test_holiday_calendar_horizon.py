"""The NYSE holiday calendar in market_data must reach at least a year past
today. Past its end, holidays count as trading days (only a log warning).
This test starts failing on 1 January of the calendar's last year: extend
_NYSE_HOLIDAYS, _NYSE_EARLY_CLOSES and _CALENDAR_LAST_YEAR from NYSE's
published schedule (nyse.com/markets/hours-calendars)."""
from datetime import date

import market_data


def test_calendar_has_at_least_a_year_left():
    end = date(market_data._CALENDAR_LAST_YEAR, 12, 31)
    left = (end - date.today()).days
    assert left >= 365, (
        f"NYSE holiday calendar ends {end} ({left} days from today, under a year). "
        f"Add the next year's holidays and early closes to market_calendar.NYSE_HOLIDAYS / "
        f"NYSE_EARLY_CLOSES and raise CALENDAR_LAST_YEAR.")


def test_last_year_constant_matches_the_data():
    years = {d.year for d in market_data._NYSE_HOLIDAYS}
    assert max(years) == market_data._CALENDAR_LAST_YEAR
    assert years == set(range(min(years), market_data._CALENDAR_LAST_YEAR + 1)), \
        "a year inside the calendar has no holidays listed"
    assert all(d.year <= market_data._CALENDAR_LAST_YEAR for d in market_data._NYSE_EARLY_CLOSES)


# NYSE's published holidays and 1:00 p.m. early closes, 2026-2028, as listed at
# https://www.nyse.com/markets/hours-calendars (read 2026-11-26 10:29 UTC; the
# page lists no 2029 table). 2028 observes no New Year's Day (Jan 1 is a Saturday).
_NYSE_PUBLISHED_HOLIDAYS = {
    2026: ("01-01", "01-19", "02-16", "04-03", "05-25", "06-19", "07-03", "09-07", "11-26",
           "12-25"),
    2027: ("01-01", "01-18", "02-15", "03-26", "05-31", "06-18", "07-05", "09-06", "11-25",
           "12-24"),
    2028: ("01-17", "02-21", "04-14", "05-29", "06-19", "07-04", "09-04", "11-23", "12-25"),
}
_NYSE_PUBLISHED_EARLY_CLOSES = {2026: ("11-27", "12-24"), 2027: ("11-26",),
                                2028: ("07-03", "11-24")}


def _dates(table):
    return {date.fromisoformat(f"{y}-{md}") for y, mds in table.items() for md in mds}


def test_the_calendar_is_nyse_published_2026_to_2028():
    import market_calendar
    assert market_calendar.CALENDAR_LAST_YEAR == 2028
    assert market_calendar.NYSE_HOLIDAYS == _dates(_NYSE_PUBLISHED_HOLIDAYS)
    assert market_calendar.NYSE_EARLY_CLOSES == _dates(_NYSE_PUBLISHED_EARLY_CLOSES)
    assert not market_calendar.NYSE_HOLIDAYS & market_calendar.NYSE_EARLY_CLOSES
    assert all(d.weekday() < 5 for d in market_calendar.NYSE_HOLIDAYS
               | market_calendar.NYSE_EARLY_CLOSES)
    # market_data re-exports the same objects (is_market_hours reads these)
    assert market_data._NYSE_HOLIDAYS is market_calendar.NYSE_HOLIDAYS
    assert market_data._NYSE_EARLY_CLOSES is market_calendar.NYSE_EARLY_CLOSES
    assert market_data._CALENDAR_LAST_YEAR == 2028
