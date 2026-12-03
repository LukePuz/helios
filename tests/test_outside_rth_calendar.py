"""stop_slippage rows' outside_rth_calendar (batch-1135 row 4): NYSE regular
hours by market_calendar (weekends, full-day holidays, 13:00 early closes),
recorded beside outside_rth, which stays the weekday 09:30-16:00 test."""
import inspect
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

import market_calendar
import market_data
import tasks
import test_stop_slippage as _ss     # its _call / _extra (a module import: no re-collection)

NY = ZoneInfo("America/New_York")


def _et(y, m, d, h, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=NY)


@pytest.mark.parametrize("et,want", [
    (_et(2026, 11, 2, 12), False),          # a normal Monday, midday
    (_et(2026, 11, 2, 9, 30), False),       # the open
    (_et(2026, 11, 2, 9, 29), True),        # before the open
    (_et(2026, 11, 2, 16), True),           # the close
    (_et(2026, 11, 26, 10), True),          # Thanksgiving: a full-day holiday
    (_et(2026, 11, 27, 12, 59), False),     # early close day, before 13:00
    (_et(2026, 11, 27, 13), True),          # early close day, 13:00
    (_et(2026, 11, 27, 15, 30), True),      # early close day, afternoon
    (_et(2026, 11, 28, 12), True),          # Saturday
    (_et(2027, 12, 24, 11), True),          # Christmas observed 2027
])
def test_outside_rth_calendar(et, want):
    assert tasks._outside_rth_calendar(et) is want


def test_it_agrees_with_is_market_hours_inside_the_calendar():
    """On every 15-minute mark of three days, the key is the negation of
    market_data.is_market_hours except at the close itself, which
    is_market_hours includes and the record (like outside_rth) does not."""
    for day in ((2026, 11, 25), (2026, 11, 26), (2026, 11, 27)):
        for h in range(24):
            for mi in (0, 15, 30, 45):
                et = _et(*day, h, mi)
                sess = market_data._session(et.date())
                at_close = sess is not None and et.time() == sess[1]
                if at_close:
                    assert tasks._outside_rth_calendar(et) is True
                    continue
                assert tasks._outside_rth_calendar(et) is (
                    not market_data.is_market_hours(et.astimezone(timezone.utc))), et


def test_past_the_calendar_or_unreadable_is_none():
    past = _et(market_calendar.CALENDAR_LAST_YEAR + 1, 3, 1, 12)
    assert tasks._outside_rth_calendar(past) is None
    assert tasks._outside_rth_calendar("not a time") is None
    assert tasks._outside_rth_calendar(None) is None


@pytest.mark.parametrize("utc,outside_rth,calendar", [
    (datetime(2026, 11, 27, 18, 30, tzinfo=timezone.utc), False, True),   # 13:30 ET, early close
    (datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc), False, True),    # 10:00 ET, holiday
    (datetime(2026, 11, 2, 17, 0, tzinfo=timezone.utc), False, False),    # 12:00 ET, a normal day
    (datetime(2026, 11, 2, 12, 0, tzinfo=timezone.utc), True, True),      # 07:00 ET
])
def test_the_row_keeps_outside_rth_and_adds_the_calendar_key(utc, outside_rth, calendar):
    ok, act = _ss._call({"filled_qty": 10.0, "fill_price": 99.0, "fill_time": utc})
    assert ok
    x = _ss._extra(act)
    assert x["outside_rth"] is outside_rth          # unchanged: weekday 09:30-16:00 only
    assert x["outside_rth_calendar"] is calendar


def test_no_fill_time_leaves_the_calendar_key_null():
    ok, act = _ss._call({"filled_qty": 10.0, "fill_price": 99.0, "fill_time": None})
    x = _ss._extra(act)
    assert x["outside_rth"] is None and x["outside_rth_calendar"] is None


def test_outside_rth_is_byte_identical():
    """The existing key's expression is the one it had before this record."""
    src = inspect.getsource(tasks._log_stop_slippage)
    assert ("outside_rth = et.weekday() >= 5 or not (_time(9, 30) <= t < _time(16, 0))"
            in src)
    assert '"outside_rth": outside_rth, "at_open": at_open,' in src


@pytest.mark.parametrize("bad", [object(), 0, "", datetime(2026, 11, 2, 12)])
def test_the_helper_never_raises(bad):
    """A naive datetime reads as is (its fields); anything else gives None."""
    out = tasks._outside_rth_calendar(bad)
    assert out is None or isinstance(out, bool)
