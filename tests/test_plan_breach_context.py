"""Record only (audit 2026-12-05-1123 #2): on a held name's relation row,
whether the price is still at or below the invalidation of the newest plan a
breach closed while this position was open (below_breached_level)."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

import config
from agents import plans

NOW = datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc)
OPENED = NOW - timedelta(days=20)
STOP = {"opened_at": OPENED, "stop_price": 70.0, "entry_price": 100.0}
BREACHED = {"id": 41, "source": "analyst", "status": "CLOSED",
            "close_reason": "price at or below invalidation",
            "closed_at": NOW - timedelta(days=3), "entry_price": 100.0,
            "invalidation_price": 90.0}


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setattr(config, "PLAN_BREACH_CONTEXT_RECORD_ENABLED", True, raising=False)


def _rec(price=85.0, stop=STOP, held=True, prev=BREACHED, exc=None):
    look = (patch("db.last_closed_plan", side_effect=exc) if exc
            else patch("db.last_closed_plan", return_value=prev))
    with look as m:
        out = plans._breach_context_record("NVDA", price, stop, held, NOW)
    return out, m


def test_below_a_level_broken_in_this_position():
    out, m = _rec(price=85.0)
    assert out["below_breached_level"] is True
    assert out["breached_level_gap_pct"] == pytest.approx(-5.56)
    assert out["breach_context"]["status"] == "ok"
    assert out["breach_context"]["breached_plan_id"] == 41
    assert out["breach_context"]["hours_since_breach"] == 72.0
    assert m.call_args.kwargs["close_reason"] == "price at or below invalidation"


def test_back_above_the_broken_level():
    out, _ = _rec(price=95.0)
    assert out["below_breached_level"] is False
    assert out["breached_level_gap_pct"] == pytest.approx(5.56)


def test_breach_before_this_position_does_not_count():
    out, _ = _rec(prev={**BREACHED, "closed_at": OPENED - timedelta(days=1)})
    assert out["below_breached_level"] is None
    assert out["breach_context"]["status"] == "breach_before_position"


@pytest.mark.parametrize("kw,status", [
    ({"prev": None}, "no_breach"),
    ({"stop": {"stop_price": 70.0}}, "no_opened_at"),
    ({"price": None}, "no_price"),
    ({"exc": TimeoutError("slow")}, "error:TimeoutError"),
])
def test_unknown_cases_are_none(kw, status):
    out, _ = _rec(**kw)
    assert out["below_breached_level"] is None
    assert out["breached_level_gap_pct"] is None
    assert out["breach_context"]["status"] == status


def test_not_held_or_off_records_nothing_and_reads_nothing(monkeypatch):
    out, m = _rec(held=False)
    assert out == {} and not m.called
    monkeypatch.setattr(config, "PLAN_BREACH_CONTEXT_RECORD_ENABLED", False)
    out, m = _rec()
    assert out == {} and not m.called


def test_never_raises():
    with patch("db.last_closed_plan", return_value={"closed_at": "not a time"}):
        out = plans._breach_context_record("NVDA", 85.0, STOP, True, NOW)
    assert out["below_breached_level"] is None
    assert out["breach_context"]["status"].startswith("error:")


def test_shipped_on():
    import importlib, inspect
    src = inspect.getsource(importlib.import_module("config"))
    assert "PLAN_BREACH_CONTEXT_RECORD_ENABLED = True" in src
