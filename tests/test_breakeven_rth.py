"""Profit-target breakeven move outside regular hours (limitations audit
2026-12-03 05:23 #1): with config.BREAKEVEN_RTH_ONLY on, a 1-3 share
position's breakeven move waits for regular hours and nothing is marked
taken; off (shipped), it proceeds as before and logs a "would defer" line."""
from unittest.mock import patch

import pytest

import config
import market_data
import risk_manager


def _rm():
    return object.__new__(risk_manager.RiskManager)


def _run(rth, on):
    calls = []
    with patch.object(market_data, "is_market_hours", lambda *a, **k: rth), \
         patch.object(config, "BREAKEVEN_RTH_ONLY", on), \
         patch("db.get_position_stop", return_value={"stop_price": 90.0}), \
         patch("db.set_stop_broker_order_id"), \
         patch("tasks._resting_sell_stops", return_value=[]), \
         patch("db.mark_profit_target_taken") as taken, \
         patch("tasks.manage_cancel_stop_orders_for", side_effect=lambda t: calls.append("cancel")), \
         patch("tasks.manage_stop_place",
               side_effect=lambda *a, **k: calls.append("stop") or {"order_id": 5}), \
         patch("ibkr.place_market_order") as sell:
        out = _rm()._breakeven_without_sale("IONQ", 1, 100.0)
    sell.assert_not_called()
    return out, calls, taken


def test_shipped_default_is_off():
    assert config.BREAKEVEN_RTH_ONLY is False


def test_on_outside_rth_defers_and_marks_nothing(caplog):
    with caplog.at_level("INFO"):
        out, calls, taken = _run(rth=False, on=True)
    assert out is False
    assert calls == []
    taken.assert_not_called()
    assert "breakeven move deferred to RTH" in caplog.text


def test_off_outside_rth_proceeds_and_logs_would_defer(caplog):
    with caplog.at_level("INFO"):
        out, calls, taken = _run(rth=False, on=False)
    assert out is True
    assert calls == ["cancel", "stop"]
    taken.assert_called_once_with("IONQ", 100.0, strict=True)
    assert "would defer to RTH" in caplog.text


@pytest.mark.parametrize("on", [True, False])
def test_in_rth_proceeds_either_way(caplog, on):
    with caplog.at_level("INFO"):
        out, calls, taken = _run(rth=True, on=on)
    assert out is True
    assert calls == ["cancel", "stop"]
    taken.assert_called_once()
    assert "outside regular hours" not in caplog.text
