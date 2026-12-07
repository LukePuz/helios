"""A TRIM/EXIT whose portfolio-cache position read fails or comes back empty
asks the pushed position read, and is held for one retry when that can't be
read either (limitations audit 2026-12-05 23:23 #2)."""
from unittest.mock import MagicMock, patch

import db
import execution


def _sell(action, pushed, cache_raises=True, hours=True, stop_row=None, fresh=None):
    client = MagicMock()
    if cache_raises:
        client.get_open_position.side_effect = ValueError("no position for NVDA")
    else:
        client.get_open_position.return_value = MagicMock(qty=0)
    approval = {"id": 77, "ticker": "NVDA", "action": action, "risk_json": {"shares_initial": 2}}
    with patch("ibkr.get_ib"), patch("ibkr.get_client", return_value=client), \
         patch("execution._schedule_held_sell_retry") as retry, \
         patch("market_data.is_market_hours", return_value=hours), \
         patch("execution._log_skipped_sell") as skipped, \
         patch("db.get_position_stop", return_value=stop_row), \
         patch("execution._pushed_shares_held", return_value=pushed) as pr, \
         patch("ibkr.get_fresh_stock_positions",
               side_effect=fresh if isinstance(fresh, Exception) else None,
               return_value=fresh if isinstance(fresh, dict) else {}) as fr, \
         patch("ibkr.place_market_order") as order, \
         patch("alerts._send") as send:
        result = execution.execute_approved(approval, trigger="auto")
    _sell.sent = [c.args[0] for c in send.call_args_list]
    _sell.skipped, _sell.fresh, _sell.pushed = skipped, fr, pr
    return result, execution.last_outcome_reason(), retry, order


def test_off_hours_is_the_closed_market_skip_not_unreadable():
    for pushed in (None, 0.0, 3.0):
        result, reason, retry, order = _sell("EXIT", pushed, hours=False)
        assert result is False and reason == "skipped: market closed, sell not sent (stop kept)"
        _sell.skipped.assert_called_once()
        _sell.pushed.assert_not_called()
        _sell.fresh.assert_not_called()
        retry.assert_not_called()
        order.assert_not_called()
        assert not any("Check TWS" in t for t in _sell.sent)


def test_unreadable_in_market_hours_holds_alerts_and_schedules_one_retry():
    result, reason, retry, order = _sell("TRIM", None)
    assert reason.startswith(db.HELD_SELL_POSITION_PREFIX)
    retry.assert_called_once()
    order.assert_not_called()
    assert any("NOT SENT" in t and "could not be read" in t for t in _sell.sent)


def test_pushed_read_of_zero_or_short_without_a_stop_record_is_no_position():
    for pushed in (0.0, -3.0):
        result, reason, retry, order = _sell("TRIM", pushed)
        assert reason == "failed: no position to sell"
        retry.assert_not_called()
        order.assert_not_called()
        _sell.fresh.assert_not_called()


def test_zero_reads_with_a_stop_record_ask_a_fresh_read():
    result, reason, retry, order = _sell("TRIM", 0.0, stop_row={"stop_price": 1}, fresh={})
    assert reason == "failed: no position to sell"
    _sell.fresh.assert_called_once()
    result, reason, retry, order = _sell("TRIM", 0.0, stop_row={"stop_price": 1}, fresh={"NVDA": 2.0})
    assert reason.startswith(db.HELD_SELL_POSITION_PREFIX)     # a TRIM is held
    result, reason, retry, order = _sell("TRIM", 0.0, stop_row={"stop_price": 1},
                                         fresh=TimeoutError("slow"))
    assert reason.startswith(db.HELD_SELL_POSITION_PREFIX)
    assert any("could not be read" in t for t in _sell.sent)


def test_a_trim_is_held_even_when_the_pushed_read_shows_shares():
    # Its remainder's stop would be sized from the same empty cache.
    result, reason, retry, order = _sell("TRIM", 3.0, cache_raises=False)
    assert reason.startswith(db.HELD_SELL_POSITION_PREFIX)
    retry.assert_called_once()
    order.assert_not_called()
    assert any("missing from the portfolio cache" in t for t in _sell.sent)


def test_an_exit_uses_the_pushed_count():
    # The EXIT gets past the position read: no hold, no "no position".
    result, reason, retry, order = _sell("EXIT", 3.0, cache_raises=False)
    assert reason != "failed: no position to sell"
    assert not (reason or "").startswith(db.HELD_SELL_POSITION_PREFIX)
    retry.assert_not_called()


def _retry_run(cache_positions, pushed):
    import tasks
    from types import SimpleNamespace
    approval = {"id": 9, "ticker": "NVDA", "action": "EXIT", "status": "FAILED",
                "timestamp": "2026-12-07T15:00:00+00:00"}
    client = MagicMock()
    client.get_all_positions.return_value = cache_positions
    with patch("db.get_approval_by_id", return_value=approval), \
         patch("market_data.is_market_hours", return_value=True), \
         patch("ibkr.get_client", return_value=client), \
         patch("execution._pushed_shares_held", return_value=pushed), \
         patch("db.get_position_stop", return_value=None), \
         patch("db.has_newer_ticker_activity", return_value=False), \
         patch("db.claim_failed_sell_for_retry",
               return_value=db.HELD_SELL_POSITION_PREFIX + ", sell not sent") as claim, \
         patch("db.update_approval_status") as status, \
         patch("execution.execute_approved", return_value=True) as ex:
        tasks.retry_held_sell.run(9)
    return claim, status, ex


def test_retry_confirms_an_empty_cache_with_the_pushed_read():
    claim, status, ex = _retry_run([], 2.0)
    ex.assert_called_once()
    claim, status, ex = _retry_run([], 0.0)
    ex.assert_not_called()
    assert "no position held" in status.call_args.kwargs["reason"]
    claim, status, ex = _retry_run([], None)
    ex.assert_not_called()
    assert "position read failed" in status.call_args.kwargs["reason"]


def test_an_exit_uses_a_fresh_count_when_both_reads_were_zero():
    result, reason, retry, order = _sell("EXIT", 0.0, stop_row={"stop_price": 1}, fresh={"NVDA": 2.0})
    _sell.fresh.assert_called_once()
    assert reason != "failed: no position to sell"
    assert not (reason or "").startswith(db.HELD_SELL_POSITION_PREFIX)


def test_a_short_fresh_read_is_no_position():
    result, reason, retry, order = _sell("EXIT", -3.0, stop_row={"stop_price": 1}, fresh={"NVDA": -3.0})
    assert reason == "failed: no position to sell"
    order.assert_not_called()


def test_retry_asks_a_fresh_read_when_a_stop_record_exists():
    import tasks
    approval = {"id": 9, "ticker": "NVDA", "action": "EXIT", "status": "FAILED",
                "timestamp": "2026-12-07T15:00:00+00:00"}
    client = MagicMock()
    client.get_all_positions.return_value = []

    def run(fresh):
        with patch("db.get_approval_by_id", return_value=approval), \
             patch("market_data.is_market_hours", return_value=True), \
             patch("ibkr.get_client", return_value=client), \
             patch("execution._pushed_shares_held", return_value=0.0), \
             patch("db.get_position_stop", return_value={"stop_price": 1}), \
             patch("ibkr.get_fresh_stock_positions",
                   side_effect=fresh if isinstance(fresh, Exception) else None,
                   return_value=fresh if isinstance(fresh, dict) else {}), \
             patch("db.has_newer_ticker_activity", return_value=False), \
             patch("db.claim_failed_sell_for_retry",
                   return_value=db.HELD_SELL_POSITION_PREFIX + ", sell not sent"), \
             patch("db.update_approval_status") as status, \
             patch("execution.execute_approved", return_value=True) as ex:
            tasks.retry_held_sell.run(9)
        return status, ex
    status, ex = run({"NVDA": 2.0})
    ex.assert_called_once()
    status, ex = run({})
    ex.assert_not_called()
    assert "no position held" in status.call_args.kwargs["reason"]
    status, ex = run(TimeoutError("slow"))
    ex.assert_not_called()
    assert "position read failed" in status.call_args.kwargs["reason"]
