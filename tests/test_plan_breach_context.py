"""Record only (audits 2026-12-05 11:23 #2, 13:23 #2-#3): on a held name's
plan rows (relation, NEW_PLAN, SEEDED), whether the price is still at or
below the invalidation of the newest and of the oldest plan a breach closed
while this position was open, and how many breaches the position has had."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

import config
from agents import plans

NOW = datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc)
OPENED = NOW - timedelta(days=20)
STOP = {"opened_at": OPENED, "stop_price": 70.0, "entry_price": 100.0}
FIRST = {"id": 30, "closed_at": NOW - timedelta(days=9), "invalidation_price": 95.0}
LAST = {"id": 41, "closed_at": NOW - timedelta(days=3), "invalidation_price": 90.0}
TWO = {"n": 2, "first": FIRST, "last": LAST}


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setattr(config, "PLAN_BREACH_CONTEXT_RECORD_ENABLED", True, raising=False)


def _rec(price=85.0, stop=STOP, held=True, got=TWO, exc=None):
    look = (patch("db.breached_plans_since", side_effect=exc) if exc
            else patch("db.breached_plans_since", return_value=got))
    with look as m:
        out = plans._breach_context_record("NVDA", price, stop, held, NOW)
    return out, m


def test_below_both_broken_levels():
    out, m = _rec(price=85.0)
    assert out["below_breached_level"] is True and out["below_first_breached_level"] is True
    assert out["breached_level_gap_pct"] == pytest.approx(-5.56)
    assert out["first_breached_level_gap_pct"] == pytest.approx(-10.53)
    assert out["n_breaches_in_position"] == 2
    ctx = out["breach_context"]
    assert ctx["status"] == "ok" and ctx["breached_plan_id"] == 41 and ctx["first_breached_plan_id"] == 30
    assert ctx["hours_since_breach"] == 72.0
    args, kw = m.call_args
    assert args == ("NVDA", OPENED) and kw["close_reason"] == "price at or below invalidation"


def test_above_the_newest_line_but_below_the_first():
    out, _ = _rec(price=92.0)
    assert out["below_breached_level"] is False
    assert out["below_first_breached_level"] is True


@pytest.mark.parametrize("kw,status,n", [
    ({"got": {"n": 0, "first": None, "last": None}}, "no_breach", 0),
    ({"stop": {"stop_price": 70.0}}, "no_opened_at", None),
    ({"price": None}, "no_price", 2),
    ({"exc": TimeoutError("slow")}, "error:TimeoutError", None),
])
def test_unknown_cases_are_none(kw, status, n):
    out, _ = _rec(**kw)
    assert out["below_breached_level"] is None and out["below_first_breached_level"] is None
    assert out["breached_level_gap_pct"] is None
    assert out["n_breaches_in_position"] == n
    assert out["breach_context"]["status"] == status


def test_no_opened_at_makes_no_read():
    _, m = _rec(stop={"stop_price": 70.0})
    assert not m.called


def test_not_held_or_off_records_nothing_and_reads_nothing(monkeypatch):
    out, m = _rec(held=False)
    assert out == {} and not m.called
    monkeypatch.setattr(config, "PLAN_BREACH_CONTEXT_RECORD_ENABLED", False)
    out, m = _rec()
    assert out == {} and not m.called


def test_never_raises():
    with patch("db.breached_plans_since",
               return_value={"n": 1, "first": FIRST, "last": {"id": 1, "closed_at": "not a time"}}):
        out = plans._breach_context_record("NVDA", 85.0, STOP, True, NOW)
    assert out["below_breached_level"] is None
    assert out["breach_context"]["status"].startswith("error:")


def test_new_plan_and_seeded_rows_carry_it():
    """The first verdict after a breach has no active plan: its NEW_PLAN or
    SEEDED row carries the record too (audit 13:23 #2)."""
    import inspect
    src = inspect.getsource(plans)
    for rel in ('"relation": "NEW_PLAN"', '"relation": "SEEDED"'):
        block = src[src.index(rel):]
        block = block[:block.index("_LADDER_SNAPSHOT_KEYS")]
        assert "_breach_context_record(ticker, price, stop, held, now)" in block, rel


def test_shipped_on():
    import importlib, inspect
    src = inspect.getsource(importlib.import_module("config"))
    assert "PLAN_BREACH_CONTEXT_RECORD_ENABLED = True" in src


def test_db_read_picks_both_ends(monkeypatch):
    import db
    rows = [(30, FIRST["closed_at"], 95), (35, NOW, 92), (41, LAST["closed_at"], 90)]

    class Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None): self.sql, self.params = sql, params
        def fetchall(self): return rows

    class Conn:
        def cursor(self): return Cur()
        def rollback(self): pass

    monkeypatch.setattr(db, "_get_conn", lambda: Conn())
    monkeypatch.setattr(db, "_put_conn", lambda c: None)
    got = db.breached_plans_since("NVDA", OPENED)
    assert got["n"] == 3 and got["first"]["id"] == 30 and got["last"]["id"] == 41
    assert got["last"]["invalidation_price"] == 90.0
    rows = []
    assert db.breached_plans_since("NVDA", OPENED) == {"n": 0, "first": None, "last": None}
