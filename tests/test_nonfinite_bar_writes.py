"""A bar with a NaN price never replaces a stored bar (db._upsert_price_bars_cur),
and scripts/repair_nonfinite_bars.py refills only what it can check."""
import importlib.util
import os
from datetime import date
from unittest.mock import MagicMock

import pytest

import db

NAN = float("nan")
GOOD = {"date": "2025-12-23", "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 10}
EMPTY = {"date": "2025-12-22", "open": NAN, "high": NAN, "low": NAN, "close": NAN, "volume": 0}


@pytest.mark.parametrize("bar,finite", [
    (GOOD, True), (EMPTY, False), ({**GOOD, "low": float("inf")}, False),
    ({**GOOD, "open": None}, False), ({"date": "x"}, False)])
def test_finite_bar(bar, finite):
    assert db._finite_bar(bar) is finite


def test_empty_bar_does_nothing_on_conflict_and_a_good_bar_updates():
    cur = MagicMock()
    db._upsert_price_bars_cur(cur, "QQQ", [EMPTY, GOOD])
    (empty_sql, empty_args), (good_sql, good_args) = [c.args for c in cur.execute.call_args_list]
    assert "ON CONFLICT (ticker, date) DO NOTHING" in empty_sql and "UPDATE" not in empty_sql
    assert "ON CONFLICT (ticker, date) DO UPDATE SET" in good_sql and "close=EXCLUDED.close" in good_sql
    assert (empty_args[1], good_args[1]) == ("2025-12-22", "2025-12-23")


def test_rescale_also_rescales_the_stored_row_under_an_empty_bar(monkeypatch):
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchall.return_value = []
    monkeypatch.setattr(db, "_get_conn", lambda: conn)
    monkeypatch.setattr(db, "_put_conn", lambda c: None)
    assert db.rescale_and_upsert_price_bars("NVDA", 0.1, [EMPTY, GOOD]) is not None
    upd = [c.args for c in cur.execute.call_args_list if "UPDATE price_history SET open=open*" in c.args[0]]
    assert upd[0][1][-3:] == ("2025-12-23", "2025-12-23", ["2025-12-23"])
    assert db.rescale_and_upsert_price_bars("NVDA", 0.1, [EMPTY]) is None


def _repair():
    path = os.path.join(os.path.dirname(os.path.abspath(db.__file__)), "scripts", "repair_nonfinite_bars.py")
    spec = importlib.util.spec_from_file_location("_repair_nonfinite_bars", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


D, N = date(2025, 12, 22), date(2025, 12, 23)


def _bar(close):
    return {"open": close, "high": close, "low": close, "close": close, "volume": 1}


@pytest.mark.parametrize("fetched,stored,status", [
    ({D: _bar(10.0), N: _bar(11.0)}, {N: 11.05}, "ok"),
    ({N: _bar(11.0)}, {N: 11.0}, "no_bar"),
    ({D: _bar(NAN), N: _bar(11.0)}, {N: 11.0}, "not_finite"),
    ({D: _bar(10.0)}, {}, "no_neighbour"),
    ({D: _bar(10.0), N: _bar(11.0)}, {N: 110.0}, "other_basis"),
])
def test_repair_judges_each_bar(fetched, stored, status):
    got, bar = _repair().judge(D, fetched, stored)
    assert got == status and (bar is not None) == (status == "ok")
