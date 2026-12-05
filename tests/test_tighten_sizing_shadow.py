"""Sizing records the calendar's tighten_sizing events, log-only (audit
11-06 11:34 #6): the flag had writers and no reader."""
from unittest.mock import patch

from agents import crew


def test_records_only_flagged_events():
    events = [{"event_date": "2026-11-06", "scope": "macro", "event_type": "jobs_report",
               "ticker": "MACRO", "action_flags": {"tighten_sizing": True}},
              {"event_date": "2026-11-07", "scope": "ticker", "event_type": "earnings",
               "ticker": "NVDA", "action_flags": {}}]
    with patch("catalyst_service.client.upcoming_events", return_value=events) as up:
        out = crew._tighten_sizing_shadow("NVDA")
    assert up.call_args.kwargs["days_ahead"] == crew._TIGHTEN_SIZING_LOOKAHEAD_DAYS
    assert out["n"] == 1 and out["events"][0]["event_type"] == "jobs_report"


def test_never_raises():
    with patch("catalyst_service.client.upcoming_events", side_effect=RuntimeError("db")):
        out = crew._tighten_sizing_shadow("NVDA")
    assert out["n"] is None and out["error"] == "RuntimeError"


# print_window (audit 2026-12-03 21:23 #1, roadmap 04gu): record only.
from datetime import datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")


def _at(h, m):
    return datetime(2026, 12, 4, h, m, tzinfo=ET)


JOBS = {"date": "2026-12-04", "event_type": "jobs_report"}


def test_minutes_since_the_jobs_print():
    assert crew._macro_print_window([JOBS], now=_at(9, 30)) == \
        {"event_type": "jobs_report", "minutes_since_print": 60.0, "n_today": 1}


def test_before_the_print_is_negative():
    assert crew._macro_print_window([JOBS], now=_at(8, 0))["minutes_since_print"] == -30.0


def test_fomc_is_at_14_and_the_latest_past_print_wins():
    rows = [{"date": "2026-12-04", "event_type": "cpi_release"},
            {"date": "2026-12-04", "event_type": "fomc_meeting"}]
    assert crew._macro_print_window(rows, now=_at(14, 10))["event_type"] == "fomc_meeting"
    out = crew._macro_print_window(rows, now=_at(10, 0))
    assert out["event_type"] == "cpi_release" and out["minutes_since_print"] == 90.0


def test_none_without_a_timed_event_today():
    assert crew._macro_print_window([{"date": "2026-12-05", "event_type": "jobs_report"}],
                                    now=_at(9, 30)) is None
    assert crew._macro_print_window([{"date": "2026-12-04", "event_type": "election"}],
                                    now=_at(9, 30)) is None


def test_date_objects_are_read_and_the_shadow_carries_the_key():
    from datetime import date
    assert crew._macro_print_window([{"date": date(2026, 12, 4), "event_type": "jobs_report"}],
                                    now=_at(9, 0))["minutes_since_print"] == 30.0
    with patch("catalyst_service.client.upcoming_events", return_value=[]):
        assert crew._tighten_sizing_shadow("NVDA")["print_window"] is None


def test_print_window_never_raises():
    assert crew._macro_print_window([{"date": None, "event_type": "jobs_report"}], now="bad") == \
        {"error": "AttributeError"}
