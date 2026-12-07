"""Pre-open Yahoo warm-up for the stale-quote fallback (tasks.
warm_yahoo_fallback, quote_fallback.warm_fetch; limitations audit
2026-12-06 15:23 #4). No network: the Yahoo reads are patched."""
import threading
from unittest.mock import patch

import pytest

import quote_fallback
import tasks


def test_off_reads_nothing():
    with patch("config.STALE_QUOTE_FALLBACK_ENABLED", False), \
         patch("quote_fallback._fetch_bars_bounded") as fetch:
        assert tasks.warm_yahoo_fallback.run() == "off"
    fetch.assert_not_called()


def test_on_makes_one_bounded_spy_read():
    with patch("config.STALE_QUOTE_FALLBACK_ENABLED", True), \
         patch("quote_fallback._fetch_bars_bounded", return_value=("b", "d", None)) as fetch:
        assert tasks.warm_yahoo_fallback.run() == "ok"
    fetch.assert_called_once_with("SPY", tasks._WARM_YAHOO_TIMEOUT_S)
    assert tasks._WARM_YAHOO_TIMEOUT_S <= 10


def test_a_hung_read_is_bounded_and_starts_the_cooldown():
    release = threading.Event()

    def hang(ticker):
        release.wait(5)

    try:
        with patch("quote_fallback.minute_bars", side_effect=hang), \
             patch("quote_fallback.daily_bars"):
            assert quote_fallback.warm_fetch("SPY", 0.2) == "timeout"
            # a second warm-up in this process within the cooldown reads nothing
            assert quote_fallback.warm_fetch("SPY", 0.2) == "cooldown"
    finally:
        release.set()


@pytest.mark.parametrize("exc_at", ["fetch", "cooldown_check", "warm_fetch"])
def test_never_raises(exc_at):
    with patch("config.STALE_QUOTE_FALLBACK_ENABLED", True):
        if exc_at == "fetch":
            with patch("quote_fallback.minute_bars", side_effect=RuntimeError("yf")), \
                 patch("quote_fallback.daily_bars"):
                assert tasks.warm_yahoo_fallback.run() == "RuntimeError"
        elif exc_at == "warm_fetch":
            with patch("quote_fallback.warm_fetch", side_effect=ValueError("x")):
                assert tasks.warm_yahoo_fallback.run() == "error:ValueError"
        else:
            with patch("quote_fallback._in_fetch_cooldown", side_effect=KeyError("x")):
                assert quote_fallback.warm_fetch("SPY", 1) == "error:KeyError"


def test_beat_entry_runs_twice_before_the_open_on_ops_with_a_short_expiry():
    entry = tasks.app.conf.beat_schedule["warm-yahoo-fallback"]
    assert entry["task"] == "tasks.warm_yahoo_fallback"
    sched = entry["schedule"]
    assert sched.hour == {9} and sched.minute == {20, 27}
    assert sched.day_of_week == {1, 2, 3, 4, 5}
    assert entry["options"]["queue"] == "ops"
    assert 0 < entry["options"]["expires"] <= 180   # a late copy never runs past ~09:30
    assert "tasks.warm_yahoo_fallback" in tasks.app.tasks


def test_each_run_writes_one_yahoo_warm_row():
    with patch("config.STALE_QUOTE_FALLBACK_ENABLED", True), \
         patch("quote_fallback._fetch_bars_bounded", return_value=(None, None, "timeout")), \
         patch("db.log_activity_queued") as q:
        assert tasks.warm_yahoo_fallback.run() == "timeout"
    (stage, ticker, _msg, _sent, x), = [c.args for c in q.call_args_list]
    assert stage == "yahoo_warm" and ticker == "SPY" and x["result"] == "timeout"
    assert isinstance(x["pid"], int) and x["secs"] >= 0


def test_off_writes_no_row_and_a_row_failure_never_raises():
    with patch("config.STALE_QUOTE_FALLBACK_ENABLED", False), \
         patch("db.log_activity_queued") as q:
        tasks.warm_yahoo_fallback.run()
    q.assert_not_called()
    with patch("config.STALE_QUOTE_FALLBACK_ENABLED", True), \
         patch("quote_fallback._fetch_bars_bounded", return_value=("b", "d", None)), \
         patch("db.log_activity_queued", side_effect=RuntimeError("queue")):
        assert tasks.warm_yahoo_fallback.run() == "ok"
