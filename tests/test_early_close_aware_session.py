"""config.EARLY_CLOSE_AWARE_SESSION (default off): on an NYSE early close
(13:00 ET), market_regime.completed_bars keeps the day's finished bar from
the close, and crew._earnings_timing calls a print from the close "AMC".
Off, both read 16:00 exactly as before."""
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pandas as pd

import config
from agents import crew
from agents.market_regime import completed_bars

NY = ZoneInfo("America/New_York")
EARLY = date(2026, 11, 27)        # market_calendar.NYSE_EARLY_CLOSES
NORMAL = date(2026, 11, 25)


def _bars(day):
    return [{"date": (day - timedelta(days=2)).isoformat(), "close": 1.0},
            {"date": day.isoformat(), "close": 2.0}]


def _old_completed_bars(bars, now):
    """completed_bars as it was before the switch (trial-1132-preview 3d0e219)."""
    if not bars:
        return bars
    et = now.astimezone(NY)
    if bars[-1].get("date") == et.date().isoformat() and (et.hour, et.minute) < (16, 0):
        return bars[:-1]
    return bars


def _grid(day):
    start = datetime(day.year, day.month, day.day, 9, 0, tzinfo=NY)
    return [start + timedelta(minutes=m) for m in range(0, 9 * 60, 7)]   # 09:00-17:59


def test_the_switch_ships_off():
    assert config.EARLY_CLOSE_AWARE_SESSION is False


def test_off_completed_bars_is_unchanged_on_both_days():
    for day in (EARLY, NORMAL):
        for now in _grid(day):
            bars = _bars(day)
            assert completed_bars(bars, now=now) == _old_completed_bars(bars, now), now


def test_on_keeps_the_finished_bar_from_the_early_close():
    with patch.object(config, "EARLY_CLOSE_AWARE_SESSION", True):
        at = lambda h, m: datetime(2026, 11, 27, h, m, tzinfo=NY)
        assert len(completed_bars(_bars(EARLY), now=at(12, 59))) == 1     # still trading
        assert len(completed_bars(_bars(EARLY), now=at(13, 0))) == 2      # closed
        assert len(completed_bars(_bars(EARLY), now=at(13, 30))) == 2
    with patch.object(config, "EARLY_CLOSE_AWARE_SESSION", False):
        assert len(completed_bars(_bars(EARLY), now=datetime(2026, 11, 27, 13, 30, tzinfo=NY))) == 1


def test_on_a_normal_day_is_unchanged():
    with patch.object(config, "EARLY_CLOSE_AWARE_SESSION", True):
        for now in _grid(NORMAL):
            bars = _bars(NORMAL)
            assert completed_bars(bars, now=now) == _old_completed_bars(bars, now), now


def test_on_differs_only_from_the_early_close_to_16_00():
    changed = []
    with patch.object(config, "EARLY_CLOSE_AWARE_SESSION", True):
        for now in _grid(EARLY):
            if completed_bars(_bars(EARLY), now=now) != _old_completed_bars(_bars(EARLY), now):
                changed.append(now)
    assert changed and all((13, 0) <= (t.hour, t.minute) < (16, 0) for t in changed)


def test_regime_completed_bars_off_still_wins():
    with patch.object(config, "EARLY_CLOSE_AWARE_SESSION", True), \
         patch.object(config, "REGIME_COMPLETED_BARS", False):
        assert len(completed_bars(_bars(EARLY), now=datetime(2026, 11, 27, 12, 0, tzinfo=NY))) == 2


# ---------------------------------------------------------------- earnings timing

def _df(*stamps):
    idx = pd.DatetimeIndex(pd.to_datetime(list(stamps), utc=True).tz_convert("America/New_York"),
                           name="Earnings Date")
    return pd.DataFrame({"EPS Estimate": [1.0] * len(stamps),
                         "Reported EPS": [float("nan")] * len(stamps)}, index=idx)


STAMPS = ("2026-11-27 13:30:00-05:00", "2026-11-25 13:30:00-05:00", "2026-12-24 15:00:00-05:00",
          "2026-12-01 16:05:00-05:00", "2026-12-02 12:30:00-05:00", "2026-12-03 07:00:00-05:00")


def _timings(on: bool):
    df = _df(*STAMPS)
    days = [date.fromisoformat(s[:10]) for s in STAMPS]
    with patch.object(crew, "_fetch_earnings_dates", return_value=df), \
         patch.object(config, "EARLY_CLOSE_AWARE_SESSION", on):
        return {d: crew._earnings_timing("NVDA", d) for d in days}


def test_off_timing_labels_are_unchanged():
    off = _timings(False)
    assert {d.isoformat(): t["time_of_day"] for d, t in off.items()} == {
        "2026-11-27": "during", "2026-11-25": "during", "2026-12-24": "during",
        "2026-12-01": "AMC", "2026-12-02": "during", "2026-12-03": "BMO"}


def test_on_a_print_after_the_early_close_is_amc_and_nothing_else_moves():
    off, on = _timings(False), _timings(True)
    assert on[date(2026, 11, 27)]["time_of_day"] == "AMC"
    assert on[date(2026, 12, 24)]["time_of_day"] == "AMC"
    for d in off:
        if d not in (date(2026, 11, 27), date(2026, 12, 24)):
            assert on[d] == off[d], d                   # whole record, not only the label
        else:
            assert {k: v for k, v in on[d].items() if k != "time_of_day"} == \
                   {k: v for k, v in off[d].items() if k != "time_of_day"}


def test_on_a_print_before_the_early_close_is_still_during():
    df = _df("2026-11-27 12:59:00-05:00")
    with patch.object(crew, "_fetch_earnings_dates", return_value=df), \
         patch.object(config, "EARLY_CLOSE_AWARE_SESSION", True):
        assert crew._earnings_timing("NVDA", EARLY)["time_of_day"] == "during"


def test_on_the_amc_label_moves_an_earnings_day_review_to_pre():
    """crew.review_held_position turns an 'AMC' earnings-day review into
    'pre' (the print is ahead): with the switch on, a 13:30 print on 11-27
    now does."""
    df = _df("2026-11-27 13:30:00-05:00")
    orig = crew._earnings_review_event
    for on, phase in ((False, "day"), (True, "pre")):
        with patch.object(crew, "_earnings_review_event",
                          side_effect=lambda t, d: orig(t, d, today=EARLY)), \
             patch.object(crew, "_fetch_earnings_dates", return_value=df), \
             patch.object(config, "EARLY_CLOSE_AWARE_SESSION", on), \
             patch.object(crew, "_analyze_held_position", return_value={}) as an:
            crew.review_held_position("NVDA", None, {}, {}, earnings_date=EARLY)
        ev = an.call_args.kwargs["event"]
        assert ev["earnings_timing"]["time_of_day"] == ("AMC" if on else "during")
        assert ev["earnings_phase"] == phase, on
