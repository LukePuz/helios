"""The one Yahoo re-read in the first minute after the open
(execution._rth_reread_wait_s / _stale_quote_fallback): a "bar_not_rth"
reject at 09:30:00-09:30:59 ET waits until about 09:30:30 and reads once
more; any other reason or time reads once. No network, no DB, no broker."""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

import execution
# Imported here, not in the harness: its _REAL_LIVE_CHECK must be read before
# conftest's shipped-mode stub of that function is in place.
import test_stale_quote_fallback_live as live_file

STALE = {"price": 100.0, "is_stale": True, "age_minutes": 2251.0, "market_open": True,
         "price_source": "daily_fallback"}


def _utc(h, m, s, day=7):
    # 2026-12-07 is a Monday; ET is UTC-5 in December.
    return datetime(2026, 12, day, h + 5, m, s, tzinfo=timezone.utc)


@pytest.mark.parametrize("when,expected", [
    (_utc(9, 30, 12), 18.0),          # typical first read: wait to 09:30:30
    (_utc(9, 30, 0), 20.0),           # capped at the max wait
    (_utc(9, 30, 28), 5.0),           # at least the min wait
    (_utc(9, 30, 59), 5.0),
    (_utc(9, 29, 59), 0.0),           # before the open: no re-read
    (_utc(9, 31, 0), 0.0),            # after the first minute: no re-read
    (_utc(9, 33, 25), 0.0),
    (_utc(9, 30, 12, day=12), 0.0),   # Saturday
])
def test_wait_only_in_the_first_minute(when, expected):
    assert execution._rth_reread_wait_s(when) == pytest.approx(expected)


def test_wait_never_raises():
    assert execution._rth_reread_wait_s("not a datetime") == 0.0


def _rec(reason, accepted=False, bar_at=None, price=None):
    return {"accepted": accepted, "reason": reason, "source": "yahoo_1m", "price": price,
            "bar_at": bar_at, "age_min": 0.3 if accepted else None,
            "in_rth": accepted or None, "max_age_min": 2, "gap": None,
            "gap_status": None}


def _call(recs, wait):
    check = MagicMock(side_effect=recs)
    sleep = MagicMock()
    with patch("config.STALE_QUOTE_FALLBACK_ENABLED", True), \
         patch("market_data.is_market_hours", return_value=True), \
         patch("quote_fallback.live_fallback_check", check), \
         patch("execution._rth_reread_wait_s", return_value=wait), \
         patch("execution._rth_reread_sleep", sleep), \
         patch("db.log_activity_queued") as queued:
        out = execution._stale_quote_fallback("NVDA", {"id": 1}, "BUY", STALE, 100.0)
    rows = [c.args[4] for c in queued.call_args_list if c.args[0] == "quote_fallback_used"]
    assert len(rows) == 1
    return out, check, sleep, rows[0]


def test_bar_not_rth_in_the_first_minute_rereads_once_and_can_accept():
    ok = _rec("ok", accepted=True, bar_at="2026-12-07T09:30:00-05:00", price=101.0)
    out, check, sleep, row = _call(
        [_rec("bar_not_rth", bar_at="2026-12-07T09:29:00-05:00"), ok], 18.0)
    assert check.call_count == 2
    sleep.assert_called_once_with(18.0)
    assert out is not None and out["price"] == 101.0 and out["price_source"] == "yahoo_1m"
    assert row["accepted"] is True and row["reason"] == "ok"
    assert row["rth_reread"] == {"wait_s": 18.0, "first_reason": "bar_not_rth",
                                 "first_bar_at": "2026-12-07T09:29:00-05:00"}


def test_a_second_bar_not_rth_takes_the_stale_branch_without_a_third_read():
    out, check, sleep, row = _call([_rec("bar_not_rth"), _rec("bar_not_rth")], 18.0)
    assert out is None
    assert check.call_count == 2 and sleep.call_count == 1
    assert row["reason"] == "bar_not_rth" and row["rth_reread"]["wait_s"] == 18.0


def test_bar_not_rth_outside_the_first_minute_reads_once():
    out, check, sleep, row = _call([_rec("bar_not_rth")], 0.0)
    assert out is None and check.call_count == 1
    sleep.assert_not_called()
    assert row["rth_reread"] is None


@pytest.mark.parametrize("reason", ["too_old", "timeout", "cooldown", "quote_error",
                                    "no_sizing_price", "fetch_error", "error"])
def test_other_rejects_never_reread(reason):
    with patch("execution._rth_reread_wait_s", side_effect=AssertionError("asked")):
        check = MagicMock(return_value=_rec(reason))
        with patch("config.STALE_QUOTE_FALLBACK_ENABLED", True), \
             patch("market_data.is_market_hours", return_value=True), \
             patch("quote_fallback.live_fallback_check", check), \
             patch("execution._rth_reread_sleep") as sleep, \
             patch("db.log_activity_queued"):
            assert execution._stale_quote_fallback("NVDA", {"id": 1}, "BUY", STALE, 100.0) is None
    assert check.call_count == 1
    sleep.assert_not_called()


def test_the_reread_adds_at_most_about_half_a_minute():
    # The re-read runs under the ticker's stop lock: the extra hold (the
    # wait plus one bounded read) stays under 30 s.
    assert execution._RTH_REREAD_MAX_WAIT_S + execution._STALE_QUOTE_FALLBACK_TIMEOUT_S <= 30


def test_summer_time_uses_new_york_time():
    # July: ET is UTC-4, so 09:30:12 ET is 13:30:12 UTC.
    assert execution._rth_reread_wait_s(
        datetime(2027, 7, 12, 13, 30, 12, tzinfo=timezone.utc)) == pytest.approx(18.0)
    assert execution._rth_reread_wait_s(
        datetime(2027, 7, 12, 14, 30, 12, tzinfo=timezone.utc)) == 0.0


def test_the_floor_holds_at_the_end_of_the_minute():
    assert execution._rth_reread_wait_s(
        datetime(2026, 12, 7, 14, 30, 59, 900000, tzinfo=timezone.utc)) == 5.0


def test_a_second_read_raising_takes_the_stale_branch_without_a_third():
    check = MagicMock(side_effect=[_rec("bar_not_rth"), RuntimeError("boom")])
    with patch("config.STALE_QUOTE_FALLBACK_ENABLED", True), \
         patch("market_data.is_market_hours", return_value=True), \
         patch("quote_fallback.live_fallback_check", check), \
         patch("execution._rth_reread_wait_s", return_value=18.0), \
         patch("execution._rth_reread_sleep"), \
         patch("db.log_activity_queued"):
        assert execution._stale_quote_fallback("NVDA", {"id": 1}, "BUY", STALE, 100.0) is None
    assert check.call_count == 2


@pytest.mark.parametrize("reason", ["timeout", "cooldown"])
def test_a_second_read_timing_out_still_records_the_reread(reason):
    out, check, sleep, row = _call([_rec("bar_not_rth"), _rec(reason)], 18.0)
    assert out is None and check.call_count == 2
    assert row["reason"] == reason and row["rth_reread"]["first_reason"] == "bar_not_rth"


def test_accepted_reread_quote_carries_the_record():
    ok = _rec("ok", accepted=True, bar_at="2026-12-07T09:30:00-05:00", price=101.0)
    out, _, _, _ = _call([_rec("bar_not_rth"), ok], 18.0)
    assert out["fallback"]["rth_reread"]["wait_s"] == 18.0


def test_market_closed_never_asks_for_the_wait():
    with patch("config.STALE_QUOTE_FALLBACK_ENABLED", True), \
         patch("market_data.is_market_hours", return_value=False), \
         patch("execution._rth_reread_wait_s", side_effect=AssertionError("asked")), \
         patch("db.log_activity_queued"):
        assert execution._stale_quote_fallback("NVDA", {"id": 1}, "BUY", STALE, 100.0) is None


def _live_harness(monkeypatch):
    """The live file's harness with its autouse clock fixture applied here:
    quote_fallback's clock at Mon 12-07 09:40 ET and the real live check
    (conftest stubs it in shipped-defaults mode)."""
    import quote_fallback
    monkeypatch.setattr(quote_fallback, "datetime", live_file._FixedDT)
    monkeypatch.setattr(quote_fallback, "live_fallback_check", live_file._REAL_LIVE_CHECK)
    return live_file


def test_end_to_end_reread_accept_places_the_order(monkeypatch):
    # Through execute_approved (the live file's harness): the first Yahoo
    # frame ends at 09:29 (pre-market), the second has the 09:30 bar.
    live = _live_harness(monkeypatch)
    monkeypatch.setattr(execution, "_rth_reread_wait_s", lambda now=None: 18.0)
    monkeypatch.setattr(execution, "_rth_reread_sleep", lambda s: None)
    frames = iter([live._minutes((9, 20), 10), live._minutes((9, 30), 10)])
    m = live._run(live._approval(), minute_fn=lambda *a, **k: next(frames))
    m["order"].assert_called_once()
    m["stale"].assert_not_called()
    row = live._fallback_row(m)
    assert row["accepted"] is True and row["rth_reread"]["wait_s"] == 18.0


def test_end_to_end_double_reject_takes_the_stale_branch_once(monkeypatch):
    live = _live_harness(monkeypatch)
    monkeypatch.setattr(execution, "_rth_reread_wait_s", lambda now=None: 18.0)
    monkeypatch.setattr(execution, "_rth_reread_sleep", lambda s: None)
    m = live._run(live._approval(), bars=live._minutes((9, 20), 10))
    m["order"].assert_not_called()
    m["stale"].assert_called_once()
    assert m["minute"].call_count == 2
    assert live._fallback_row(m)["reason"] == "bar_not_rth"


def test_no_bar_at_all_in_the_first_minute_also_rereads():
    # QUBT 11-13 09:30:12: Yahoo returned no bar, so the reason is no_price.
    ok = _rec("ok", accepted=True, bar_at="2026-12-07T09:30:00-05:00", price=101.0)
    out, check, sleep, row = _call([_rec("no_price"), ok], 18.0)
    assert check.call_count == 2 and sleep.call_count == 1
    assert out is not None and row["accepted"] is True
    assert row["rth_reread"] == {"wait_s": 18.0, "first_reason": "no_price", "first_bar_at": None}


def test_end_to_end_empty_frame_then_the_0930_bar(monkeypatch):
    live = _live_harness(monkeypatch)
    monkeypatch.setattr(execution, "_rth_reread_wait_s", lambda now=None: 18.0)
    monkeypatch.setattr(execution, "_rth_reread_sleep", lambda s: None)
    frames = iter([live._minutes((9, 30), 0), live._minutes((9, 30), 10)])
    m = live._run(live._approval(), minute_fn=lambda *a, **k: next(frames))
    m["order"].assert_called_once()
    assert live._fallback_row(m)["rth_reread"]["first_reason"] == "no_price"
