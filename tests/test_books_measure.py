"""books.measure and scripts/book_readout.py helpers."""

from datetime import datetime, timezone

import pytest

from books import measure as M


def test_returns_from_closes():
    r = M.returns_from_closes([{"date": "a", "close": 100}, {"date": "b", "close": 110},
                               {"date": "c", "close": None}, {"date": "d", "close": 99}])
    assert r == {"b": pytest.approx(0.1)}


def test_book_series_holds_plan_until_next_close_and_signs_shorts():
    plans = {"d1": [{"ticker": "A", "weight_pct": 50.0}, {"ticker": "B", "weight_pct": -50.0}],
             "d3": [{"ticker": "A", "weight_pct": 100.0}]}
    rets = {"A": {"d1": 0.5, "d2": 0.02, "d3": 0.01, "d4": -0.01},
            "B": {"d2": 0.04, "d3": -0.02, "d4": 0.03}}
    s = M.book_series(plans, rets, ["d1", "d2", "d3", "d4"])
    assert "d1" not in s                              # no plan before d1
    assert s["d2"] == pytest.approx(0.5 * 0.02 - 0.5 * 0.04)
    assert s["d3"] == pytest.approx(0.5 * 0.01 + 0.5 * 0.02)
    assert s["d4"] == pytest.approx(-0.01)            # d3 plan
    fee = M.book_series(plans, rets, ["d2"], borrow_fee_pct_annual=2.52)
    assert fee["d2"] == pytest.approx(s["d2"] - 0.5 * 0.0252 / 252)


def test_missing_returns_listed():
    plans = {"d1": [{"ticker": "A", "weight_pct": 100.0}]}
    assert M.missing_returns(plans, {"A": {}}, ["d1", "d2"]) == [("d2", "A")]


def test_account_series_flags_flows():
    s, flagged, starts = M.account_series({"d1": 1000, "d2": 1010, "d3": 1500, "d4": 1485})
    assert s["d2"] == pytest.approx(0.01)
    assert flagged == ["d3"] and "d3" not in s
    assert s["d4"] == pytest.approx(-0.01)
    assert starts == {"d2": "d1", "d4": "d3"}


def test_interval_returns_compound_over_gaps():
    sessions = ["d1", "d2", "d3", "d4"]
    s, _, starts = M.account_series({"d1": 100, "d2": 101, "d4": 103})
    daily = {"d2": 0.01, "d3": 0.02, "d4": -0.01}
    iv = M.interval_returns(daily, starts, sessions)
    assert iv["d2"] == pytest.approx(0.01)
    assert iv["d4"] == pytest.approx(1.02 * 0.99 - 1)
    assert M.single_session(starts, sessions) == {"d2"}


def test_stats_basic_and_benchmark():
    s = {"d1": 0.01, "d2": -0.02, "d3": 0.03, "d4": 0.0}
    b = {"X": {"d1": 0.005, "d2": -0.01, "d3": 0.015, "d4": 0.0}}
    st = M.stats(s, b)
    assert st["n"] == 4
    assert st["total_return_pct"] == pytest.approx(100 * (1.01 * 0.98 * 1.03 - 1))
    assert st["max_drawdown_pct"] == pytest.approx(-2.0)
    assert st["bench"]["X"]["beta"] == pytest.approx(2.0)
    assert st["bench"]["X"]["corr"] == pytest.approx(1.0)
    assert M.stats({}) == {"n": 0}


def test_readout_account_values_takes_last_in_session_snapshot():
    import importlib.util, os
    path = os.path.join(os.path.dirname(__file__), "..", "scripts", "book_readout.py")
    spec = importlib.util.spec_from_file_location("book_readout", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    utc = timezone.utc
    snaps = [(datetime(2026, 12, 18, 15, 0, tzinfo=utc), 100.0),     # 10:00 ET
             (datetime(2026, 12, 18, 20, 55, tzinfo=utc), 101.0),    # 15:55 ET
             (datetime(2026, 12, 18, 22, 0, tzinfo=utc), 150.0),     # 17:00 ET: after close
             (datetime(2026, 12, 19, 16, 0, tzinfo=utc), 90.0)]      # Saturday
    assert mod.account_values(snaps) == {"2026-12-18": 101.0}


def test_readout_keeps_the_first_account_return_and_stops_at_the_last_bar(monkeypatch):
    """Bars are read from before --since, so the first snapshot's session is
    known; account values after the last benchmark bar are left out."""
    from datetime import date
    from scripts import book_readout as B

    asked = []

    class Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None): asked.append((sql, params))
        def fetchall(self): return []

    class Conn:
        def cursor(self): return Cur()
        def rollback(self): pass

    import db
    monkeypatch.setattr(db, "_get_conn", lambda: Conn())
    monkeypatch.setattr(db, "_put_conn", lambda c: None)
    B._fetch(date(2026, 8, 17), "live")
    bar_start = [p for s, p in asked if "price_history" in s][0][1]
    assert bar_start == date(2026, 8, 7)

    sessions = ["2026-08-14", "2026-08-17", "2026-08-18"]        # return dates, lead included
    vals = B.through_last_bar({"2026-08-17": 100.0, "2026-08-18": 101.0, "2026-08-19": 102.0}, sessions)
    ser, flagged, starts = M.account_series(vals, 8.0)
    assert ser == {"2026-08-18": pytest.approx(0.01)} and flagged == []
    assert M.single_session(starts, sessions) == {"2026-08-18"}
    assert B.through_last_bar(vals, []) == {}
