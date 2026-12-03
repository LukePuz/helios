"""NYSE session calendar: full-day holidays and 13:00 ET early closes.

No broker or network imports, so research tooling can use the same
calendar as market_data.is_market_hours without loading the broker layer.
market_data re-exports these names.
"""
from datetime import date, time as dtime

RTH_OPEN = dtime(9, 30)
RTH_CLOSE = dtime(16, 0)
EARLY_CLOSE = dtime(13, 0)
# NYSE full-day holidays and 13:00 ET early closes, 2026-2028, from NYSE's
# published calendar (https://www.nyse.com/markets/hours-calendars, read
# 2026-11-26; it lists 2026-2028). 2028 has no New Year's Day holiday (Jan 1
# is a Saturday). Extend before 2029; is_market_hours logs a warning past the
# end.
NYSE_HOLIDAYS = {date(*d) for d in (
    (2026, 1, 1), (2026, 1, 19), (2026, 2, 16), (2026, 4, 3), (2026, 5, 25), (2026, 6, 19),
    (2026, 7, 3), (2026, 9, 7), (2026, 11, 26), (2026, 12, 25),
    (2027, 1, 1), (2027, 1, 18), (2027, 2, 15), (2027, 3, 26), (2027, 5, 31), (2027, 6, 18),
    (2027, 7, 5), (2027, 9, 6), (2027, 11, 25), (2027, 12, 24),
    (2028, 1, 17), (2028, 2, 21), (2028, 4, 14), (2028, 5, 29), (2028, 6, 19),
    (2028, 7, 4), (2028, 9, 4), (2028, 11, 23), (2028, 12, 25),
)}
NYSE_EARLY_CLOSES = {date(*d) for d in ((2026, 11, 27), (2026, 12, 24), (2027, 11, 26),
                                        (2028, 7, 3), (2028, 11, 24))}
CALENDAR_LAST_YEAR = 2028


def is_regular_session(et) -> bool | None:
    """True when the ET datetime et falls in an NYSE regular session (a
    weekday that is not a full-day holiday, from RTH_OPEN up to RTH_CLOSE,
    or EARLY_CLOSE on an early-close day; the close itself is outside),
    False when it doesn't, None past CALENDAR_LAST_YEAR or for anything
    that isn't a datetime. The fields are read as given: convert to
    America/New_York first. The same rules as tasks._outside_rth_calendar,
    negated. Never raises."""
    try:
        day, t = et.date(), et.time()
        if day.year > CALENDAR_LAST_YEAR:
            return None
        if et.weekday() >= 5 or day in NYSE_HOLIDAYS:
            return False
        close = EARLY_CLOSE if day in NYSE_EARLY_CLOSES else RTH_CLOSE
        return RTH_OPEN <= t < close
    except Exception:
        return None
