"""Per-poll counts and failures for the analyst ratings feed (audit
2026-11-07 03:08 #5). Log-only."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pandas as pd

from ingestion import analyst_ratings as ar


def _df(days_ago=(1, 30)):
    now = datetime.now(timezone.utc)
    idx = pd.DatetimeIndex([now - timedelta(days=d) for d in days_ago])
    return pd.DataFrame([{"Firm": f"F{i}", "ToGrade": "Buy", "FromGrade": "Hold", "Action": "up",
                          "priceTargetAction": "", "currentPriceTarget": None, "priorPriceTarget": None}
                         for i in range(len(days_ago))], index=idx)


def _poll(by_ticker, caplog):
    def ticker(sym):
        v = by_ticker[sym]
        t = type("T", (), {})()
        if isinstance(v, Exception):
            type(t).upgrades_downgrades = property(lambda self: (_ for _ in ()).throw(v))
        else:
            t.upgrades_downgrades = v
        return t
    with patch("knowledge_loader.get_all_tickers", return_value=list(by_ticker)), \
         patch("knowledge_loader.get_etf_tickers", return_value=set()), \
         patch("yfinance.Ticker", side_effect=ticker), \
         patch("ingestion.analyst_ratings._is_seen", return_value=False), \
         patch("ingestion.analyst_ratings.time.sleep"), caplog.at_level("INFO"):
        return ar.poll_once()


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]


def test_counts_failed_empty_recent_and_returned(caplog):
    items = _poll({"NVDA": _df(), "AMD": pd.DataFrame(), "MSFT": RuntimeError("blocked")}, caplog)
    assert len(items) == 1
    assert ("Analyst ratings this poll (log-only): tickers 3 failed 1 empty 1 recent 1 returned 1"
            in caplog.text)
    assert ar._STATS["first_error"] == "MSFT: RuntimeError: blocked"
    assert _warnings(caplog) == []


def test_warns_when_every_ticker_failed(caplog):
    _poll({"NVDA": RuntimeError("x"), "AMD": RuntimeError("y")}, caplog)
    w = _warnings(caplog)
    assert len(w) == 1 and "failed for all 2" in w[0] and "NVDA: RuntimeError: x" in w[0]


def test_warns_when_no_ticker_returned_rows(caplog):
    _poll({"NVDA": pd.DataFrame(), "AMD": None, "MSFT": RuntimeError("z")}, caplog)
    assert _warnings(caplog) == ["Analyst ratings feed read no rows for any of 3 ticker(s) this poll (1 failed)"]


def test_stats_reset_each_poll(caplog):
    _poll({"NVDA": RuntimeError("x")}, caplog)
    _poll({"AMD": _df((1,))}, caplog)
    assert ar._STATS["tickers"] == 1 and ar._STATS["failed"] == 0 and ar._STATS["returned"] == 1


def test_stats_still_log_when_a_ticker_raises_mid_poll(caplog):
    import pytest
    def fetch(t):
        ar._STATS["tickers"] += 1
        if t == "AMD":
            raise ValueError("bad row")
        return []
    with patch("ingestion.analyst_ratings._fetch_for_ticker", side_effect=fetch), \
         patch("knowledge_loader.get_all_tickers", return_value=["NVDA", "AMD"]), \
         patch("knowledge_loader.get_etf_tickers", return_value=set()), \
         patch("ingestion.analyst_ratings.time.sleep"), caplog.at_level("INFO"), \
         pytest.raises(ValueError):
        ar.poll_once()
    assert "Analyst ratings this poll (log-only): tickers 2" in caplog.text


# ── staleness: the newest row across the frames (11-13..: rows, none new) ──

def _day(days_ago):
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).date().isoformat()


def _stale(caplog):
    return [w for w in _warnings(caplog) if w.startswith("Analyst ratings feed stale")]


def test_newest_within_the_window_gives_no_warning(caplog):
    items = _poll({"NVDA": _df((1, 30)), "AMD": _df((2,))}, caplog)
    assert len(items) == 2
    assert _warnings(caplog) == []
    assert f"returned 2 newest {_day(1)} (1 days)" in caplog.text


def test_newest_older_than_the_window_warns_once(caplog):
    items = _poll({"NVDA": _df((12, 40)), "AMD": _df((26,))}, caplog)
    assert items == []
    assert _warnings(caplog) == [
        f"Analyst ratings feed stale: newest row across 2 tickers is {_day(12)} (12 days)"]
    assert ar._STATS["newest"].date().isoformat() == _day(12)


def test_four_days_is_inside_the_window_and_five_is_not(caplog):
    _poll({"NVDA": _df((4, 9))}, caplog)
    assert _stale(caplog) == []
    caplog.clear()
    _poll({"NVDA": _df((5, 9))}, caplog)
    assert len(_stale(caplog)) == 1


def test_the_window_comes_from_config(caplog):
    with patch("config.ANALYST_RATINGS_STALE_DAYS", 20):
        _poll({"NVDA": _df((12,))}, caplog)
    assert _stale(caplog) == []


def test_a_naive_index_is_read_as_utc(caplog):
    df = _df((12,))
    df.index = df.index.tz_localize(None)
    _poll({"NVDA": df}, caplog)
    assert _stale(caplog) == [
        f"Analyst ratings feed stale: newest row across 1 tickers is {_day(12)} (12 days)"]


def test_empty_frames_keep_todays_behaviour(caplog):
    _poll({"NVDA": pd.DataFrame(), "AMD": None}, caplog)
    assert _warnings(caplog) == ["Analyst ratings feed read no rows for any of 2 ticker(s) this poll (0 failed)"]
    assert "returned 0 newest none" in caplog.text


def test_failed_frames_keep_todays_behaviour(caplog):
    _poll({"NVDA": RuntimeError("x"), "AMD": RuntimeError("y")}, caplog)
    w = _warnings(caplog)
    assert len(w) == 1
    assert "failed for all 2" in w[0]


def test_stale_rows_beside_a_failed_ticker_count_only_the_tickers_with_rows(caplog):
    _poll({"NVDA": _df((12,)), "AMD": RuntimeError("x"), "MSFT": pd.DataFrame()}, caplog)
    assert _warnings(caplog) == [
        f"Analyst ratings feed stale: newest row across 1 tickers is {_day(12)} (12 days)"]


def test_an_unreadable_index_leaves_newest_unset():
    ar._reset_stats()
    df = _df((1,))
    df.index = pd.Index(["not a date"])
    ar._note_newest(df)
    assert ar._STATS["newest"] is None


def test_staleness_sends_nothing(caplog):
    with patch("alerts._send") as send:
        _poll({"NVDA": _df((12,))}, caplog)
    send.assert_not_called()
    assert len(_stale(caplog)) == 1
