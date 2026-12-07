"""execute_approved when the pre-flight broker connect fails (limitations
audit 2026-12-06 03:23 #3): off-hours it takes the market-closed paths,
in hours no order is sent and a sale is held for one retry."""
import datetime
from unittest.mock import MagicMock, patch

import db
import execution

ETA = datetime.datetime(2026, 12, 7, 14, 30, tzinfo=datetime.timezone.utc)


def _run(action, hours, schedule_raises=False):
    retry_entry = MagicMock()
    if schedule_raises:
        retry_entry.apply_async.side_effect = RuntimeError("broker down")
    approval = {"id": 5, "ticker": "NVDA", "action": action, "risk_json": {"shares_initial": 2}}
    with patch("ibkr.get_ib", side_effect=ConnectionError("down")), \
         patch("market_data.is_market_hours", return_value=hours), \
         patch("market_data.next_market_open", return_value=ETA), \
         patch("tasks.retry_deferred_entry", retry_entry), \
         patch("execution._schedule_held_sell_retry") as sell_retry, \
         patch("execution._log_skipped_sell") as skipped, \
         patch("alerts._send") as send:
        result = execution.execute_approved(approval, trigger="auto")
    return (result, execution.last_outcome_reason(), retry_entry, sell_retry, skipped,
            [c.args[0] for c in send.call_args_list])


def test_off_hours_entry_is_deferred_to_the_open():
    result, reason, retry_entry, sell_retry, skipped, sent = _run("OPEN", False)
    assert result is False and reason.startswith("deferred: market closed")
    assert execution.outcome_deferred(reason)
    retry_entry.apply_async.assert_called_once()
    assert retry_entry.apply_async.call_args.kwargs["eta"] == ETA
    assert not any("Manual execution" in t for t in sent)


def test_off_hours_entry_that_cannot_schedule_fails_as_before():
    result, reason, *_ = _run("ADD", False, schedule_raises=True)
    assert reason == "failed: IBKR unreachable"


def test_off_hours_sale_is_the_closed_market_skip():
    result, reason, retry_entry, sell_retry, skipped, sent = _run("EXIT", False)
    assert reason == "skipped: market closed, sell not sent (stop kept)"
    skipped.assert_called_once()
    assert skipped.call_args.kwargs["read_price"] is False
    sell_retry.assert_not_called()


def test_in_hours_sale_is_held_for_one_retry():
    result, reason, retry_entry, sell_retry, skipped, sent = _run("TRIM", True)
    assert reason.startswith(db.HELD_SELL_BROKER_PREFIX)
    sell_retry.assert_called_once()
    assert any("No order was sent" in t for t in sent)


def test_in_hours_entry_fails_without_a_manual_trade_prompt():
    result, reason, retry_entry, sell_retry, skipped, sent = _run("OPEN", True)
    assert reason == "failed: IBKR unreachable"
    retry_entry.apply_async.assert_not_called()
    assert sent and not any("Manual execution" in t for t in sent)


def test_skipped_sell_log_can_skip_the_price_read():
    with patch("ibkr.get_latest_price") as price, patch("db.log_signal") as log_signal:
        execution._log_skipped_sell("NVDA", "EXIT", 2, {"id": 5}, read_price=False)
    price.assert_not_called()
    assert log_signal.call_args.kwargs["provenance"]["price_at_skip"] is None
    with patch("ibkr.get_latest_price", return_value=1.0) as price, patch("db.log_signal"):
        execution._log_skipped_sell("NVDA", "EXIT", 2, {"id": 5})
    price.assert_called_once()
