"""
Tests for execution.py's sell-path safety properties — no live IBKR/DB
required. Covers the bugs found in the 2026-07-15 audit: TRIM oversell,
drift blocking risk-reducing sells, and phantom fills.
"""
from unittest.mock import MagicMock, patch

import pytest

import execution


@pytest.fixture(autouse=True)
def _no_exit_benchmark_stamp(monkeypatch):
    """These tests count the close's own SQL; the post-commit
    exit_benchmark_at stamp is tested in test_exit_benchmark_at.py."""
    import db
    monkeypatch.setattr(db, "_stamp_exit_benchmark_at", lambda *a, **k: None)



@pytest.fixture(autouse=True)
def _gap_check_reads_no_gap(monkeypatch):
    """The gap check now returns "unreadable" without bars (M148), which
    blocks a BUY; tests that aren't about it get "no_gap". Tests that are
    patch market_data.check_gap_confirmation themselves, which wins."""
    import market_data
    monkeypatch.setattr(market_data, "check_gap_confirmation",
                        lambda ticker, today=None: {"status": "no_gap"})


@pytest.fixture(autouse=True)
def _regular_hours():
    """Default to regular hours; tests about closed markets patch it themselves."""
    with patch("market_data.is_market_hours", return_value=True):
        yield


@pytest.fixture(autouse=True)
def _no_prior_stop():
    """BUY fills look up the existing stop to decide whether this is an ADD
    (execution._whole_position_stop). Default: a fresh position."""
    with patch("db.get_position_stop", return_value=None):
        yield


# A fresh quote for BUY tests that aren't about the pre-order price check: a
# BUY with no quote at all takes the stale branch and defers.
_FRESH = {"price": 100.0, "is_stale": False, "age_minutes": 1.0, "market_open": True}


def _approval(action="TRIM", shares_initial=100, price_at_sizing=100.0, stop_loss_price=90.0):
    return {
        "id": 1,
        "ticker": "NVDA",
        "action": action,
        "conviction": 7,
        "thesis_bucket": "Accelerator",
        "stop_loss_price": stop_loss_price,
        "risk_json": {
            "shares_initial": shares_initial,
            "price_at_sizing": price_at_sizing,
            "stop_loss_price": stop_loss_price,
        },
    }


class TestSellClampAndDrift:
    def test_trim_clamps_to_owned_shares(self):
        """TRIM sized at 100 shares but only 30 are held must sell 30, not
        100 — selling more than owned would flip the account short."""
        approval = _approval(action="TRIM", shares_initial=100)
        position = MagicMock(qty=30.0)
        ibkr_client = MagicMock()
        ibkr_client.get_open_position.return_value = position

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client", return_value=ibkr_client), \
             patch("ibkr.cancel_stop_orders_for", return_value=0), \
             patch("ibkr.place_market_order") as mock_order, \
             patch("ibkr.get_latest_price", return_value=100.0), \
             patch("market_data.get_priced_quote", return_value=None), \
             patch("config.USE_BRACKET_ORDERS", False), \
             patch("db.log_trade"), patch("db.log_order", return_value=1), \
             patch("db.update_order_fill"), patch("db.delete_position_stop"), \
             patch("db.get_position_stop", return_value=None), \
             patch("db.log_trade_outcome"), \
             patch("alerts.send_trade_alert"):
            mock_order.return_value = {"order_id": 1, "fill_price": 100.0, "filled_qty": 30.0}
            execution.execute_approved(approval)

        sold_qty = mock_order.call_args[0][2]
        assert sold_qty == 30.0

    def test_exit_sells_full_held_quantity_ignoring_sizing(self):
        """EXIT must sell the actual held quantity, not whatever
        shares_initial happened to be sized at for a fresh entry."""
        approval = _approval(action="EXIT", shares_initial=999)
        position = MagicMock(qty=42.0)
        ibkr_client = MagicMock()
        ibkr_client.get_open_position.return_value = position

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client", return_value=ibkr_client), \
             patch("ibkr.cancel_stop_orders_for", return_value=0), \
             patch("ibkr.place_market_order") as mock_order, \
             patch("ibkr.get_latest_price", return_value=100.0), \
             patch("market_data.get_priced_quote", return_value=None), \
             patch("config.USE_BRACKET_ORDERS", False), \
             patch("db.log_trade"), patch("db.log_order", return_value=1), \
             patch("db.update_order_fill"), patch("db.delete_position_stop"), \
             patch("db.close_trade_outcome"), \
             patch("db.log_trade_outcome"), \
             patch("alerts.send_trade_alert"):
            mock_order.return_value = {"order_id": 1, "fill_price": 100.0, "filled_qty": 42.0}
            execution.execute_approved(approval)

        sold_qty = mock_order.call_args[0][2]
        assert sold_qty == 42.0

    def test_part_filled_exit_leaves_the_outcome_for_reconcile(self):
        """Professor M121: a part fill used to close the outcome at that
        part's price; reconcile closes it from the cumulative fill."""
        approval = _approval(action="EXIT", shares_initial=999)
        ibkr_client = MagicMock()
        ibkr_client.get_open_position.return_value = MagicMock(qty=42.0)
        for filled, closes in ((20.0, False), (42.0, True)):
            with patch("ibkr.get_ib"), \
                 patch("ibkr.get_client", return_value=ibkr_client), \
                 patch("ibkr.cancel_stop_orders_for", return_value=0), \
                 patch("ibkr.place_market_order",
                       return_value={"order_id": 1, "fill_price": 100.0, "filled_qty": filled}), \
                 patch("ibkr.get_latest_price", return_value=100.0), \
                 patch("market_data.get_priced_quote", return_value=None), \
                 patch("config.USE_BRACKET_ORDERS", False), \
                 patch("db.log_trade"), patch("db.log_order", return_value=1), \
                 patch("db.update_order_fill") as upd, patch("db.delete_position_stop"), \
                 patch("db.close_trade_outcome") as close, \
                 patch("db.log_trade_outcome"), \
                 patch("alerts.send_trade_alert"):
                execution.execute_approved(approval)
            assert close.called is closes
            assert upd.call_args.args[3] == ("filled" if closes else "partial")

    def test_part_filled_exit_keeps_the_stop_record_and_queues_the_remainder(self):
        """Audit 2026-11-02 #2: a part-filled EXIT deleted the stop record, so
        the unsold shares had no stop and nothing to restore one from. The
        record now stays until flat and the remainder is queued for a stop."""
        approval = _approval(action="EXIT", shares_initial=999)
        ibkr_client = MagicMock()
        ibkr_client.get_open_position.return_value = MagicMock(qty=42.0)
        for filled, deletes in ((20.0, False), (42.0, True)):
            with patch("ibkr.get_ib"), \
                 patch("ibkr.get_client", return_value=ibkr_client), \
                 patch("ibkr.cancel_stop_orders_for", return_value=0), \
                 patch("ibkr.place_market_order",
                       return_value={"order_id": 1, "fill_price": 100.0, "filled_qty": filled}), \
                 patch("ibkr.get_latest_price", return_value=100.0), \
                 patch("market_data.get_priced_quote", return_value=None), \
                 patch("config.USE_BRACKET_ORDERS", False), \
                 patch("db.log_trade"), patch("db.log_order", return_value=7), \
                 patch("db.update_order_fill"), patch("db.delete_position_stop") as delete, \
                 patch("db.close_trade_outcome"), patch("db.log_trade_outcome"), \
                 patch("tasks._queue_reprotect") as queue, patch("alerts._send"), \
                 patch("alerts.send_trade_alert"):
                execution.execute_approved(approval)
            assert delete.called is deletes
            if deletes:
                queue.assert_not_called()
            else:
                queue.assert_called_once()
                assert queue.call_args.args[0] == "NVDA"
                assert queue.call_args.args[1] == {"intent": "EXIT", "id": 7}

    def test_sell_not_aborted_by_large_drift(self):
        """A >8% price move must never block a risk-reducing sell — that's
        backwards (big moves are often exactly why you're exiting), and
        combined with cancelling stops first it used to strand the
        position both unsold and unprotected."""
        approval = _approval(action="EXIT", price_at_sizing=100.0)
        position = MagicMock(qty=10.0)
        ibkr_client = MagicMock()
        ibkr_client.get_open_position.return_value = position

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client", return_value=ibkr_client), \
             patch("ibkr.cancel_stop_orders_for", return_value=1) as mock_cancel, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("ibkr.get_latest_price", return_value=115.0), \
             patch("market_data.get_priced_quote",
                   return_value={"price": 115.0, "is_stale": False, "age_minutes": 1, "market_open": True}), \
             patch("config.USE_BRACKET_ORDERS", False), \
             patch("db.log_trade"), patch("db.log_order", return_value=1), \
             patch("db.update_order_fill"), patch("db.delete_position_stop"), \
             patch("db.close_trade_outcome"), \
             patch("db.log_trade_outcome"), \
             patch("alerts.send_trade_alert"):
            mock_order.return_value = {"order_id": 1, "fill_price": 115.0, "filled_qty": 10.0}
            result = execution.execute_approved(approval)

        assert result is True
        mock_order.assert_called_once()  # sell actually went through
        mock_cancel.assert_called_once()  # stop still gets cancelled before the sell

    def test_buy_is_aborted_by_large_drift(self):
        """The drift guard should still protect BUYs — only sells are exempt."""
        approval = _approval(action="ADD", price_at_sizing=100.0)
        approval["action"] = "ADD"

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client"), \
             patch("risk_manager.RiskManager") as mock_rm_cls, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("ibkr.get_latest_price", return_value=115.0), \
             patch("market_data.get_priced_quote",
                   return_value={"price": 115.0, "is_stale": False, "age_minutes": 1, "market_open": True}), \
             patch("market_data.is_market_hours", return_value=True), \
             patch("alerts._send"):
            mock_rm_cls.return_value.is_halted.return_value = False
            result = execution.execute_approved(approval)

        assert result is False
        mock_order.assert_not_called()


class TestPostSellPositionRead:
    """Audit 2026-11-22 08:56 #3: an EXIT was sized from the portfolio cache,
    which lags a fill by minutes. After an ADD inside the lag it sold only the
    old shares, deleted the stop record and closed the outcome: the added
    shares had no stop and no record. The pushed ib.positions() read
    (ibkr.get_broker_stock_qty, never reqPositions) now sizes the EXIT at the
    larger count, and a full fill deletes the record only when that read,
    after the settle wait, shows the position flat."""

    def _run(self, pushed, cache=42.0, action="EXIT", filled=None):
        """pushed: the position reads in call order (a qty, or an exception)."""
        approval = _approval(action=action, shares_initial=10 if action == "TRIM" else 999)
        client = MagicMock()
        client.get_open_position.return_value = MagicMock(qty=cache)
        sold, events = {}, []

        def place(ticker, side, qty, *a, **k):
            sold["qty"] = qty
            events.append("sell")
            return {"order_id": 1, "fill_price": 100.0,
                    "filled_qty": qty if filled is None else filled}

        reads = list(pushed)

        def read(ticker, settle=False):
            events.append(("read", ticker, settle))
            r = reads.pop(0)
            if isinstance(r, BaseException):
                raise r
            return r

        ib = MagicMock()
        # Only the waits after the sale: the sell path's own ib.sleep calls
        # (around the stop cancel) come before it.
        ib.sleep.side_effect = lambda s: events.append(("sleep", s)) if "sell" in events else None
        with patch("ibkr.get_ib", return_value=ib), \
             patch("ibkr.get_client", return_value=client), \
             patch("ibkr.get_broker_stock_qty", side_effect=read), \
             patch("ibkr.get_fresh_stock_positions") as req_positions, \
             patch("ibkr.cancel_stop_orders_for", return_value=0), \
             patch("ibkr.place_market_order", side_effect=place), \
             patch("ibkr.get_latest_price", return_value=100.0), \
             patch("market_data.get_priced_quote", return_value=None), \
             patch("config.USE_BRACKET_ORDERS", False), \
             patch("db.log_trade"), patch("db.log_order", return_value=7), \
             patch("db.update_order_fill"), patch("db.delete_position_stop") as delete, \
             patch("db.close_trade_outcome") as close, patch("db.log_trade_outcome"), \
             patch("tasks._queue_reprotect") as queue, patch("alerts._send") as alert, \
             patch("alerts.send_trade_alert"):
            execution.execute_approved(approval)
        req_positions.assert_not_called()   # no reqPositions on these paths
        return sold.get("qty"), events, delete, close, queue, alert

    def test_clean_exit_unchanged(self):
        qty, events, delete, close, queue, alert = self._run([42.0, 0.0])
        assert qty == 42.0
        delete.assert_called_once_with("NVDA"); close.assert_called_once()
        assert close.call_args.kwargs["exit_source"] == "model_exit"
        queue.assert_not_called(); alert.assert_not_called()
        # Sizing read before the sale; after it, the settle wait, then the read.
        assert [e for e in events if e != "sell" and e[0] == "read"] == [("read", "NVDA", True)] * 2
        i = events.index("sell")
        assert events[i + 1:] == [("sleep", execution.POST_SELL_SETTLE_S), ("read", "NVDA", True)]

    def test_stale_low_cache_sells_the_pushed_count(self):
        qty, _, delete, close, queue, _ = self._run([50.0, 0.0])
        assert qty == 50.0
        delete.assert_called_once_with("NVDA"); queue.assert_not_called()

    def test_a_lower_pushed_read_does_not_shrink_the_exit(self):
        qty, *_ = self._run([30.0, 0.0])
        assert qty == 42.0

    def test_failed_sizing_read_uses_the_cache(self):
        qty, _, delete, *_ = self._run([RuntimeError("not connected"), 0.0])
        assert qty == 42.0
        delete.assert_called_once_with("NVDA")

    def test_shares_left_after_a_full_fill_keep_the_record_and_protect_them(self):
        # The ADD fills after the sizing read: the read after the sale shows
        # its shares still held.
        qty, _, delete, close, queue, alert = self._run([42.0, 8.0])
        assert qty == 42.0
        delete.assert_not_called(); close.assert_not_called()
        queue.assert_called_once()
        assert queue.call_args.args[:2] == (
            "NVDA", {"intent": "EXIT", "id": 7, "exit_source": "model_exit"})
        text = alert.call_args[0][0]
        assert "MAY HAVE LEFT SHARES" in text and "8 shares still held" in text

    def test_a_failed_read_after_the_sale_keeps_the_record(self):
        qty, _, delete, close, queue, alert = self._run([42.0, RuntimeError("not connected")])
        delete.assert_not_called(); close.assert_not_called()
        queue.assert_called_once()
        assert queue.call_args.args[1]["exit_source"] == "model_exit"
        assert "read after the sale failed" in alert.call_args[0][0]

    def test_a_late_position_message_gets_one_more_settle(self):
        """Review of 578ada2 (SF-2): the first read after the fill still
        shows the pre-sale count; one more settle and read before deciding."""
        qty, events, delete, close, queue, alert = self._run([42.0, 42.0, 0.0])
        delete.assert_called_once_with("NVDA"); queue.assert_not_called(); alert.assert_not_called()
        i = events.index("sell")
        assert events[i + 1:] == [("sleep", execution.POST_SELL_SETTLE_S), ("read", "NVDA", True),
                                  ("sleep", execution.POST_SELL_RESETTLE_S), ("read", "NVDA", True)]
        qty, events, delete, close, queue, alert = self._run([42.0, 42.0, 42.0])
        delete.assert_not_called(); queue.assert_called_once()
        assert "42 shares still held" in alert.call_args[0][0]

    def test_no_second_settle_when_the_first_read_moved(self):
        qty, events, *_ = self._run([50.0, 8.0])
        assert events.count(("read", "NVDA", True)) == 2   # sizing + one after the sale

    def test_a_short_after_the_sale_is_worded_as_a_short(self):
        qty, _, delete, close, queue, alert = self._run([42.0, -3.0])
        delete.assert_not_called()
        text = alert.call_args[0][0]
        assert "SHORT of 3 shares" in text and "still held" not in text

    def test_part_filled_exit_reads_nothing_after_the_sale(self):
        qty, events, delete, close, queue, alert = self._run([42.0], filled=20.0)
        assert events == [("read", "NVDA", True), "sell"]   # sizing only, no settle wait
        delete.assert_not_called(); queue.assert_called_once()
        assert queue.call_args.args[1] == {"intent": "EXIT", "id": 7}   # no label: unchanged
        assert "PART-FILLED" in alert.call_args[0][0]

    def test_trim_sizing_reads_no_pushed_position(self):
        qty, events, *_ = self._run([], action="TRIM")
        assert qty == 10.0
        assert events == ["sell"]


class TestHaltCheckFailsClosed:
    def test_a_failed_halt_check_blocks_the_buy(self):
        """Audit A1031-1053-2: an unchecked halt must not let a buy through."""
        approval = _approval(action="ADD", price_at_sizing=100.0)
        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client"), \
             patch("risk_manager.RiskManager") as mock_rm_cls, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("ibkr.get_latest_price", return_value=100.0), \
             patch("market_data.get_priced_quote",
                   return_value={"price": 100.0, "is_stale": False, "age_minutes": 1, "market_open": True}), \
             patch("market_data.is_market_hours", return_value=True), \
             patch("alerts._send"):
            mock_rm_cls.return_value.is_halted.side_effect = RuntimeError("db down")
            result = execution.execute_approved(approval)
        assert result is False and execution.last_outcome_reason() == "blocked: halt check failed"
        mock_order.assert_not_called()

    def test_an_unreadable_halt_check_blocks_with_its_own_reason(self):
        approval = _approval(action="ADD", price_at_sizing=100.0)
        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client"), \
             patch("risk_manager.RiskManager") as mock_rm_cls, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("alerts._send") as send:
            mock_rm_cls.return_value.is_halted.return_value = True
            mock_rm_cls.return_value.halt_unknown = True
            result = execution.execute_approved(approval)
        assert result is False and execution.last_outcome_reason() == "blocked: halt check unreadable"
        assert "No halt is set" in send.call_args[0][0]
        mock_order.assert_not_called()


class TestPhantomFills:
    def test_zero_fill_records_nothing(self):
        """An order that submits but doesn't confirm a fill within the wait
        window must never be recorded as a full-size trade — that
        diverges DB state from the broker (phantom position, phantom
        stop for shares that may not exist)."""
        approval = _approval(action="ADD", shares_initial=50)

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client"), \
             patch("risk_manager.RiskManager") as mock_rm_cls, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("ibkr.get_latest_price", return_value=100.0), \
             patch("market_data.get_priced_quote", return_value=dict(_FRESH)), \
             patch("market_data.is_market_hours", return_value=True), \
             patch("config.USE_BRACKET_ORDERS", False), \
             patch("db.log_trade") as mock_log_trade, \
             patch("db.log_order") as mock_log_order, \
             patch("db.upsert_position_stop") as mock_upsert_stop, \
             patch("alerts._send"):
            mock_rm_cls.return_value.is_halted.return_value = False
            mock_order.return_value = {"order_id": 55, "fill_price": None, "filled_qty": 0.0}
            result = execution.execute_approved(approval)

        assert result is False
        mock_log_trade.assert_not_called()
        mock_upsert_stop.assert_not_called()
        # The unconfirmed order IS logged (status="unconfirmed") for
        # reconciliation, distinct from a confirmed fill.
        assert mock_log_order.call_args.kwargs.get("status") == "unconfirmed"


class TestMarketHoursGate:
    """Regression coverage for the 2026-07-26 incident: a DAY market BUY
    submitted while the market was closed got queued by IBKR for the next
    session instead of rejected, and the 30s fill-wait then declared the
    trade FAILED without ever cancelling the now-orphaned, still-live
    order. New entries (OPEN/ADD) must never even attempt an order while
    the market is closed; risk-reducing sells (TRIM/EXIT) are deliberately
    exempt."""

    def test_new_entry_blocked_when_market_closed(self):
        """Blocked, and a single retry gets scheduled for the next open —
        added 2026-07-28 alongside the 5:00 AM wake, so pre-market
        analysis that finishes before 9:30 isn't just discarded."""
        import datetime
        approval = _approval(action="ADD")
        fake_eta = datetime.datetime(2026, 7, 28, 13, 30, tzinfo=datetime.timezone.utc)

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client"), \
             patch("risk_manager.RiskManager") as mock_rm_cls, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("market_data.is_market_hours", return_value=False), \
             patch("market_data.next_market_open", return_value=fake_eta), \
             patch("tasks.retry_deferred_entry") as mock_retry_task, \
             patch("tasks.stale_quote_fallback_shadow"), \
             patch("alerts._send"):
            mock_rm_cls.return_value.is_halted.return_value = False
            result = execution.execute_approved(approval)

        assert result is False
        mock_order.assert_not_called()
        mock_retry_task.apply_async.assert_called_once_with(
            args=[approval["id"]], eta=fake_eta, queue="ops",
        )

    def test_sell_not_sent_when_market_closed_and_stop_kept(self):
        """Limitations audit 20:53 A2053-3: outside regular hours the broker
        call cancels a DAY market SELL anyway, but the stop had already been
        cancelled and was never put back. Now the order isn't sent and the
        stop isn't touched (same outcome for the sale, stop kept)."""
        approval = _approval(action="EXIT", shares_initial=100)

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client") as mock_client, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("tasks.manage_cancel_stop_orders_for") as cancel, \
             patch("market_data.is_market_hours", return_value=False), \
             patch("ibkr.get_latest_price", return_value=101.5), \
             patch("db.log_signal") as log_signal, \
             patch("alerts._send") as send:
            mock_client.return_value.get_open_position.return_value = MagicMock(qty=100)
            assert execution.execute_approved(approval) is False

        mock_order.assert_not_called()
        cancel.assert_not_called()
        assert "market closed" in execution.last_outcome_reason()
        assert "NOT SENT" in send.call_args[0][0]
        # Log-only record of the skipped sell (audit A0903-4)
        assert log_signal.call_args.args[1] == "SELL_SKIPPED_CLOSED"
        assert log_signal.call_args.kwargs["provenance"]["price_at_skip"] == 101.5

    def test_rule_sell_recheck_skips_before_stop_cancel(self):
        """A sale the trim/exit rule routed is skipped, stop untouched, when
        the sell switch is off by execution time, the ticker is now exempt,
        its context is no longer live, a TRIM would leave fewer than the
        minimum shares, a one-share EXIT now has a partial sale (shares
        bought since) or TRIM_EXIT_ONE_SHARE_TRIM is no longer "exit", or
        the recheck raises. An untagged sell is not rechecked."""
        cases = [
            ("EXIT", 5, {"TRIM_EXIT_LIVE": False}, "switched off since routing", None),
            ("TRIM", 1, {"TRIM_EXIT_EXEMPT_TICKERS": ("NVDA",)}, "ticker exempt since routing", None),
            ("TRIM", 1, {"TRIM_EXIT_LIVE_CONTEXTS": ()}, "context not live", None),
            ("TRIM", 5, {}, "trim would leave too few shares", None),     # 5 of the 5 still held
            ("EXIT", 1, {"TRIM_EXIT_ONE_SHARE_TRIM": "exit"},
             "one-share exit, but a partial sale exists now", "trim_one_share_exit"),
            ("EXIT", 1, {"TRIM_EXIT_ONE_SHARE_TRIM": "hold"},
             "one-share exit no longer enabled", "trim_one_share_exit"),
            ("TRIM", 1, {"TRIM_EXIT_MIN_REMAINING_SHARES": "x"}, "recheck failed", None),
        ]
        base = {"TRIM_EXIT_ENABLED": True, "TRIM_EXIT_LIVE": True, "TRIM_EXIT_EXEMPT_TICKERS": (),
                "TRIM_EXIT_LIVE_CONTEXTS": ("earnings_pre",), "TRIM_EXIT_MIN_REMAINING_SHARES": 1,
                "TRIM_EXIT_FRACTION": 0.33}
        for action, shares, flags, why, reason in cases:
            approval = _approval(action=action, shares_initial=shares)
            approval["risk_json"]["trim_exit"] = {"row_id": 55, "action": action,
                                                  "context": "earnings_pre", "reason": reason}
            with patch("ibkr.get_ib"), \
                 patch("ibkr.get_client") as mock_client, \
                 patch("ibkr.place_market_order") as mock_order, \
                 patch("ibkr.cancel_stop_orders_for") as ibkr_cancel, \
                 patch("tasks.manage_cancel_stop_orders_for") as cancel, \
                 patch("db.log_signal"), patch("alerts._send"), \
                 patch.multiple("config", create=True, **{**base, **flags}):
                mock_client.return_value.get_open_position.return_value = MagicMock(qty=5)
                assert execution.execute_approved(approval) is False
            reason = execution.last_outcome_reason()
            assert reason.startswith(f"skipped: trim/exit rule {why}") and reason.endswith("(stop kept)")
            mock_order.assert_not_called()
            cancel.assert_not_called()
            ibkr_cancel.assert_not_called()
        # The same TRIM without the tag goes on to the sale.
        approval = _approval(action="TRIM", shares_initial=5)
        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client") as mock_client, \
             patch("ibkr.cancel_stop_orders_for", return_value=0), \
             patch("ibkr.place_market_order",
                   return_value={"order_id": 1, "fill_price": 100.0, "filled_qty": 5.0}) as mock_order, \
             patch("ibkr.get_latest_price", return_value=100.0), \
             patch("market_data.get_priced_quote", return_value=None), \
             patch("config.USE_BRACKET_ORDERS", False), \
             patch("config.TRIM_EXIT_LIVE", False), \
             patch("db.log_trade"), patch("db.log_order", return_value=1), \
             patch("db.update_order_fill"), patch("db.delete_position_stop"), \
             patch("db.log_trade_outcome"), patch("db.close_trade_outcome"), \
             patch("alerts.send_trade_alert"), patch("alerts._send"):
            mock_client.return_value.get_open_position.return_value = MagicMock(qty=5)
            execution.execute_approved(approval)
        assert mock_order.call_args[0][2] == 5

    def test_sell_cancelled_unfilled_restores_stop(self):
        approval = _approval(action="TRIM", shares_initial=40)
        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client") as mock_client, \
             patch("ibkr.place_market_order",
                   return_value={"order_id": 9, "filled_qty": 0, "fill_price": None,
                                 "status": "Cancelled"}), \
             patch("tasks.manage_cancel_stop_orders_for", return_value=1), \
             patch("ibkr.get_latest_price", return_value=100.0), \
             patch("market_data.get_priced_quote", return_value=None), \
             patch("execution._restore_stop_after_failed_sell") as restore, \
             patch("db.log_order"), patch("alerts._send"):
            mock_client.return_value.get_open_position.return_value = MagicMock(qty=100)
            assert execution.execute_approved(approval) is False
        restore.assert_called_once_with(approval["ticker"], floor=None)
        assert "stop restored" in execution.last_outcome_reason()

    def test_sell_with_an_unconfirmed_cancel_leaves_the_stop_down(self):
        """A market-closed cancel that place_market_order couldn't confirm
        (PendingCancel after the poll, or a Cancelled only a rejection set)
        may still fill: no stop restore, an unconfirmed orders row for
        reconcile."""
        import ibkr
        for status in ("PendingCancel", ibkr.CANCEL_REJECTED_STATUS):
            approval = _approval(action="TRIM", shares_initial=40)
            with patch("ibkr.get_ib"), \
                 patch("ibkr.get_client") as mock_client, \
                 patch("ibkr.place_market_order",
                       return_value={"order_id": 9, "filled_qty": 0, "fill_price": None,
                                     "status": status}), \
                 patch("tasks.manage_cancel_stop_orders_for", return_value=1), \
                 patch("ibkr.get_latest_price", return_value=100.0), \
                 patch("market_data.get_priced_quote", return_value=None), \
                 patch("execution._restore_stop_after_failed_sell") as restore, \
                 patch("execution._finish_dead_sell_row") as finish_dead, \
                 patch("execution._log_unconfirmed_order") as unconfirmed, \
                 patch("db.log_order"), patch("alerts._send"):
                mock_client.return_value.get_open_position.return_value = MagicMock(qty=100)
                assert execution.execute_approved(approval) is False
            restore.assert_not_called()
            finish_dead.assert_not_called()
            unconfirmed.assert_called_once()
            assert unconfirmed.call_args.kwargs["status"] == "unconfirmed"
            assert execution.last_outcome_reason().startswith("unconfirmed")


class TestStalePriceBuyGuard:
    """Regression coverage for the 2026-07-29 TER incident: right at market
    open, IBKR's intraday bars aren't populated yet, so get_priced_quote
    falls back to a stale daily close. That stale price used to be fed
    straight into the drift check, which then compared it against a
    price_at_sizing computed from the same pre-gap close -- ~0% apparent
    drift, guard never fires. Six queued retries all bought into a ~13%
    earnings gap this way. A BUY now retries briefly for a fresh quote and
    aborts rather than compare stale-to-stale; SELLs are unaffected."""

    def _stale_quote(self, price=100.0):
        return {"price": price, "is_stale": True, "age_minutes": 2251.0, "market_open": True}

    def _fresh_quote(self, price=100.0):
        return {"price": price, "is_stale": False, "age_minutes": 1.0, "market_open": True}

    def test_buy_defers_and_retries_when_price_stays_stale(self):
        """First miss must schedule a retry, not permanently abort.

        Incident 2026-07-30/31: this path used to be a dead end -- no
        retry at all, unlike the market-hours-closed and gap-confirmation
        gates -- and IBKR's HMDS intraday-bar service reliably has no data
        for the first few minutes after the open, so this silently killed
        5 conviction-7/8 approvals on 2026-07-31 alone. Now retries on the
        same bounded shape as GAP_CONFIRMATION_*."""
        approval = _approval(action="ADD", price_at_sizing=100.0)

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client"), \
             patch("risk_manager.RiskManager") as mock_rm_cls, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("market_data.get_priced_quote", return_value=self._stale_quote()), \
             patch("market_data.is_market_hours", return_value=True), \
             patch("tasks.retry_deferred_entry") as mock_retry_task, \
             patch("tasks.stale_quote_fallback_shadow"), \
             patch("time.sleep"), \
             patch("alerts._send") as mock_alert:
            mock_rm_cls.return_value.is_halted.return_value = False
            result = execution.execute_approved(approval, price_retry_attempt=1)

        assert result is False
        mock_order.assert_not_called()
        assert "WAITING FOR FRESH PRICE" in mock_alert.call_args[0][0]
        mock_retry_task.apply_async.assert_called_once()
        _, kwargs = mock_retry_task.apply_async.call_args
        assert kwargs["args"] == [approval["id"], 1, 2]  # gap unchanged, price attempt 1 -> 2

    def test_later_checks_of_the_same_wait_send_no_notice(self):
        """Only the first check of a wait sends WAITING (audit 2026-11-07
        19:07 #7); check 2 still defers and reschedules, silently."""
        approval = _approval(action="ADD", price_at_sizing=100.0)

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client"), \
             patch("risk_manager.RiskManager") as mock_rm_cls, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("market_data.get_priced_quote", return_value=self._stale_quote()), \
             patch("market_data.is_market_hours", return_value=True), \
             patch("tasks.retry_deferred_entry") as mock_retry_task, \
             patch("tasks.stale_quote_fallback_shadow"), \
             patch("time.sleep"), \
             patch("alerts._send") as mock_alert:
            mock_rm_cls.return_value.is_halted.return_value = False
            result = execution.execute_approved(approval, price_retry_attempt=2)

        assert result is False
        mock_order.assert_not_called()
        assert not any("WAITING" in c[0][0] for c in mock_alert.call_args_list)
        mock_retry_task.apply_async.assert_called_once()

    def test_none_on_the_last_recheck_keeps_the_stale_quote(self):
        """A stale first quote, then None on all three re-checks, must still
        defer: the None used to replace the stale quote, which skipped both
        the stale guard and the drift check, and the BUY went ahead."""
        approval = _approval(action="ADD", price_at_sizing=100.0)

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client"), \
             patch("risk_manager.RiskManager") as mock_rm_cls, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("market_data.get_priced_quote",
                   side_effect=[self._stale_quote(), None, None, None]), \
             patch("market_data.is_market_hours", return_value=True), \
             patch("tasks.retry_deferred_entry") as mock_retry_task, \
             patch("tasks.stale_quote_fallback_shadow"), \
             patch("time.sleep"), \
             patch("alerts._send") as mock_alert:
            mock_rm_cls.return_value.is_halted.return_value = False
            result = execution.execute_approved(approval, price_retry_attempt=1)

        assert result is False
        mock_order.assert_not_called()
        assert "WAITING FOR FRESH PRICE" in mock_alert.call_args[0][0]
        mock_retry_task.apply_async.assert_called_once()

    def _buy(self, quote=None, quote_exc=None, attempt=1, latest=100.0):
        """execute_approved on an ADD with get_priced_quote returning quote (or
        raising quote_exc); returns (result, order, retry, shadow, alert, latest)."""
        approval = _approval(action="ADD", price_at_sizing=100.0)
        kw = {"side_effect": quote_exc} if quote_exc else {"return_value": quote}
        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client"), \
             patch("risk_manager.RiskManager") as mock_rm_cls, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("ibkr.get_latest_price", return_value=latest) as mock_latest, \
             patch("market_data.get_priced_quote", **kw), \
             patch("market_data.is_market_hours", return_value=True), \
             patch("tasks.retry_deferred_entry") as mock_retry_task, \
             patch("tasks.stale_quote_fallback_shadow") as mock_shadow, \
             patch("time.sleep"), \
             patch("alerts._send") as mock_alert:
            mock_rm_cls.return_value.is_halted.return_value = False
            result = execution.execute_approved(approval, price_retry_attempt=attempt)
        return result, mock_order, mock_retry_task, mock_shadow, mock_alert, mock_latest

    @patch("config.STALE_QUOTE_FALLBACK_ENABLED", False)   # the stale branch with its shadow
    def test_no_quote_at_all_buy_defers_like_a_stale_quote(self, _off=None):
        """No priced quote at all used to run the drift check on the ageless
        latest price and then buy; the BUY now takes the stale branch: a
        bounded re-check, no order, no latest-price read."""
        result, order, retry, shadow, alert, latest = self._buy(quote=None, latest=101.0)
        assert result is False
        order.assert_not_called()
        latest.assert_not_called()
        assert execution.last_outcome_reason() == "deferred: stale price, re-check scheduled"
        assert retry.apply_async.call_args.kwargs["args"] == [1, 1, 2]
        text = alert.call_args[0][0]
        assert "WAITING FOR FRESH PRICE" in text and "No price could be read (check 1/4)" in text
        args = shadow.apply_async.call_args.kwargs["args"]
        assert args[3] is None and args[5:] == [100.0, "none"]

    @patch("config.STALE_QUOTE_FALLBACK_ENABLED", False)   # the stale branch with its shadow
    def test_a_raising_freshness_check_defers_the_buy(self, _off=None):
        result, order, retry, shadow, alert, latest = self._buy(quote_exc=RuntimeError("hmds"))
        assert result is False
        order.assert_not_called()
        latest.assert_not_called()
        assert execution.last_outcome_reason() == "deferred: stale price, re-check scheduled"
        retry.apply_async.assert_called_once()
        assert shadow.apply_async.call_args.kwargs["args"][6] == "error: RuntimeError"

    def test_no_quote_on_the_last_check_skips_with_a_readable_alert(self):
        from config import STALE_PRICE_MAX_RETRIES
        result, order, retry, _, alert, _ = self._buy(quote=None, attempt=STALE_PRICE_MAX_RETRIES)
        assert result is False
        order.assert_not_called()
        retry.apply_async.assert_not_called()
        assert execution.last_outcome_reason() == "skipped: price still stale after retries"
        text = alert.call_args[0][0]
        assert "Price Unavailable" in text and "ADD: still no price after 4 checks" in text

    def test_stale_alert_text_unchanged_for_a_stale_price(self):
        _, _, _, _, alert, _ = self._buy(quote=self._stale_quote(price=100.0))
        assert ("Only a stale price ($100.00) was available (check 1/4) — IBKR's intraday "
                "feed usually catches up") in alert.call_args[0][0]
        from config import STALE_PRICE_MAX_RETRIES
        _, _, _, _, alert, _ = self._buy(quote=self._stale_quote(price=100.0),
                                         attempt=STALE_PRICE_MAX_RETRIES)
        assert ("<b>NVDA</b> ADD: still only a stale price ($100.00) after 4 checks over "
                "~12 min — can't rule out") in alert.call_args[0][0]

    def test_alert_text_with_a_none_price_does_not_raise(self):
        """The trap: the stale branch formatted the price, and a None raised
        into the outer except, which went on to buy."""
        assert execution._price_text(None) is None and execution._price_text("x") is None
        assert execution._price_text(12.345) == "$12.35"
        from config import STALE_PRICE_MAX_RETRIES
        for attempt in (1, STALE_PRICE_MAX_RETRIES):
            with patch("tasks.retry_deferred_entry"), patch("tasks.stale_quote_fallback_shadow"), \
                 patch("alerts._send") as send:
                out = execution._stale_buy_outcome("NVDA", {"id": 1}, "ADD", None, None, 100.0,
                                                   1, attempt, no_quote="none")
            assert out is False and send.called
        with patch("tasks.retry_deferred_entry"), patch("tasks.stale_quote_fallback_shadow"), \
             patch("alerts._send"):
            assert execution._stale_buy_outcome("NVDA", {"id": 1}, "ADD", self._stale_quote(),
                                                "not-a-price", 100.0, 1, 1) is False

    def test_a_raise_inside_the_stale_branch_fails_without_an_order_or_a_second_retry(self):
        with patch("execution._stale_buy_outcome", side_effect=RuntimeError("boom")) as branch:
            result, order, retry, _, _, latest = self._buy(quote=self._stale_quote())
        assert result is False
        order.assert_not_called()
        latest.assert_not_called()
        assert branch.call_count == 1
        assert execution.last_outcome_reason() == "failed: stale-price check raised"
        with patch("execution._stale_buy_outcome", side_effect=RuntimeError("boom")) as branch:
            result, order, *_ = self._buy(quote_exc=ValueError("read"))
        assert result is False and branch.call_count == 1
        order.assert_not_called()
        assert execution.last_outcome_reason() == "failed: stale-price check raised"

    def test_sell_without_a_quote_or_with_a_raising_check_is_unchanged(self):
        """A SELL with no quote, or a raising check, still reads the latest
        price and sells; no stale branch, no re-check."""
        for kw in ({"return_value": None}, {"side_effect": RuntimeError("hmds")}):
            approval = _approval(action="EXIT", shares_initial=100)
            ibkr_client = MagicMock()
            ibkr_client.get_open_position.return_value = MagicMock(qty=42.0)
            with patch("ibkr.get_ib"), \
                 patch("ibkr.get_client", return_value=ibkr_client), \
                 patch("ibkr.cancel_stop_orders_for", return_value=0), \
                 patch("ibkr.place_market_order") as mock_order, \
                 patch("ibkr.get_latest_price", return_value=100.0) as mock_latest, \
                 patch("market_data.get_priced_quote", **kw), \
                 patch("execution._stale_buy_outcome") as branch, \
                 patch("config.USE_BRACKET_ORDERS", False), \
                 patch("db.log_trade"), patch("db.log_order", return_value=1), \
                 patch("db.update_order_fill"), patch("db.delete_position_stop"), \
                 patch("db.close_trade_outcome"), patch("db.log_trade_outcome"), \
                 patch("tasks.retry_deferred_entry") as mock_retry_task, \
                 patch("alerts.send_trade_alert"):
                mock_order.return_value = {"order_id": 1, "fill_price": 100.0, "filled_qty": 42.0}
                execution.execute_approved(approval)
            assert mock_order.call_args[0][2] == 42.0
            mock_latest.assert_called_once_with("NVDA")
            branch.assert_not_called()
            mock_retry_task.apply_async.assert_not_called()

    def test_stale_warning_names_the_price_source(self, caplog):
        """The STALE log line carries the quote's price_source (record only:
        the retry is the same as without it); a quote without the key logs
        source=None."""
        import logging
        for quote, want in [({**self._stale_quote(), "price_source": "daily_fallback"},
                             "source=daily_fallback"),
                            (self._stale_quote(), "source=None")]:
            approval = _approval(action="ADD", price_at_sizing=100.0)
            caplog.clear()
            with patch("ibkr.get_ib"), \
                 patch("ibkr.get_client"), \
                 patch("risk_manager.RiskManager") as mock_rm_cls, \
                 patch("ibkr.place_market_order") as mock_order, \
                 patch("market_data.get_priced_quote", return_value=quote), \
                 patch("market_data.is_market_hours", return_value=True), \
                 patch("tasks.retry_deferred_entry") as mock_retry_task, \
                 patch("tasks.stale_quote_fallback_shadow"), \
                 patch("time.sleep"), \
                 patch("alerts._send"), \
                 caplog.at_level(logging.WARNING, logger="execution"):
                mock_rm_cls.return_value.is_halted.return_value = False
                result = execution.execute_approved(approval, price_retry_attempt=1)
            assert result is False
            mock_order.assert_not_called()
            mock_retry_task.apply_async.assert_called_once()
            line = next(r.getMessage() for r in caplog.records
                        if "Price is STALE" in r.getMessage())
            assert "age=2251.0min, market_open=True, " + want in line

    def test_buy_aborts_when_price_stays_stale_after_max_retries(self):
        """Once STALE_PRICE_MAX_RETRIES is reached, give up for good rather
        than defer forever."""
        from config import STALE_PRICE_MAX_RETRIES
        approval = _approval(action="ADD", price_at_sizing=100.0)

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client"), \
             patch("risk_manager.RiskManager") as mock_rm_cls, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("market_data.get_priced_quote", return_value=self._stale_quote()), \
             patch("market_data.is_market_hours", return_value=True), \
             patch("tasks.retry_deferred_entry") as mock_retry_task, \
             patch("tasks.stale_quote_fallback_shadow"), \
             patch("time.sleep"), \
             patch("alerts._send") as mock_alert:
            mock_rm_cls.return_value.is_halted.return_value = False
            result = execution.execute_approved(approval, price_retry_attempt=STALE_PRICE_MAX_RETRIES)

        assert result is False
        mock_order.assert_not_called()
        assert "Price Unavailable" in mock_alert.call_args[0][0]
        mock_retry_task.apply_async.assert_not_called()

    def test_buy_proceeds_once_price_turns_fresh_within_retries(self):
        """The intraday feed catching up mid-retry (the common case) must
        let the order proceed with the now-fresh price, not abort."""
        approval = _approval(action="ADD", price_at_sizing=100.0)
        quotes = [self._stale_quote(), self._stale_quote(), self._fresh_quote(price=102.0)]

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client"), \
             patch("risk_manager.RiskManager") as mock_rm_cls, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("ibkr.get_latest_price", return_value=102.0), \
             patch("market_data.get_priced_quote", side_effect=quotes), \
             patch("market_data.is_market_hours", return_value=True), \
             patch("config.USE_BRACKET_ORDERS", False), \
             patch("time.sleep"), \
             patch("db.log_trade"), patch("db.log_order", return_value=1), \
             patch("db.upsert_position_stop"), patch("db.set_stop_broker_order_id"), \
             patch("db.log_trade_outcome"), patch("alerts._send"), \
             patch("alerts.send_trade_alert"):
            mock_rm_cls.return_value.is_halted.return_value = False
            mock_order.return_value = {"order_id": 1, "fill_price": 102.0, "filled_qty": 100.0}
            result = execution.execute_approved(approval)

        assert result is True
        mock_order.assert_called_once()

    def test_sell_proceeds_despite_stale_price_no_retry(self):
        """A stale price must never block or delay a risk-reducing sell --
        only BUYs get the retry-then-abort treatment."""
        approval = _approval(action="EXIT", shares_initial=100)
        position = MagicMock(qty=100.0)

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client") as mock_client, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("ibkr.cancel_stop_orders_for", return_value=0), \
             patch("market_data.get_priced_quote", return_value=self._stale_quote(price=100.0)) as mock_quote, \
             patch("db.log_trade"), patch("db.log_order"), patch("db.delete_position_stop"), \
             patch("db.close_trade_outcome"), patch("db.log_trade_outcome"), \
             patch("time.sleep") as mock_sleep, \
             patch("alerts._send"), patch("alerts.send_trade_alert"):
            mock_client.return_value.get_open_position.return_value = position
            mock_order.return_value = {"order_id": 57, "fill_price": 100.0, "filled_qty": 100.0}
            result = execution.execute_approved(approval)

        assert result is True
        mock_order.assert_called_once()
        mock_sleep.assert_not_called()
        assert mock_quote.call_count == 1  # no retry loop for a SELL


class TestGapConfirmationGuard:
    """Regression coverage for the 2026-07-29 TER incident's second half:
    even with a genuinely fresh price, execution.execute_approved had no
    concept of "this gap hasn't been confirmed yet" -- it would fire the
    instant the market-hours gate cleared. market_data.check_gap_confirmation
    now gates every BUY; these tests cover execution.py's handling of its
    three real outcomes plus the "give up" case."""

    def _fresh_quote(self, price=110.0):
        return {"price": price, "is_stale": False, "age_minutes": 1.0, "market_open": True}

    def test_buy_proceeds_when_gap_confirmed(self):
        approval = _approval(action="ADD", price_at_sizing=108.0)

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client"), \
             patch("risk_manager.RiskManager") as mock_rm_cls, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("market_data.get_priced_quote", return_value=self._fresh_quote()), \
             patch("market_data.check_gap_confirmation",
                   return_value={"status": "confirmed", "gap_pct": 0.10, "retracement_pct": 0.1,
                                 "open_price": 110.0, "prior_close": 100.0, "current_price": 109.0}), \
             patch("market_data.is_market_hours", return_value=True), \
             patch("config.USE_BRACKET_ORDERS", False), \
             patch("db.log_trade"), patch("db.log_order", return_value=1), \
             patch("db.upsert_position_stop"), patch("db.set_stop_broker_order_id"), \
             patch("db.log_trade_outcome"), patch("alerts._send"), \
             patch("alerts.send_trade_alert"):
            mock_rm_cls.return_value.is_halted.return_value = False
            mock_order.return_value = {"order_id": 1, "fill_price": 110.0, "filled_qty": 100.0}
            result = execution.execute_approved(approval)

        assert result is True
        mock_order.assert_called_once()

    def test_buy_aborts_when_gap_already_failed(self):
        approval = _approval(action="ADD", price_at_sizing=108.0)

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client"), \
             patch("risk_manager.RiskManager") as mock_rm_cls, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("market_data.get_priced_quote", return_value=self._fresh_quote()), \
             patch("market_data.check_gap_confirmation",
                   return_value={"status": "failed", "gap_pct": 0.10, "retracement_pct": 0.6,
                                 "open_price": 110.0, "prior_close": 100.0, "current_price": 104.0}), \
             patch("market_data.is_market_hours", return_value=True), \
             patch("alerts._send") as mock_alert:
            mock_rm_cls.return_value.is_halted.return_value = False
            result = execution.execute_approved(approval)

        assert result is False
        mock_order.assert_not_called()
        assert "Gap Reversing" in mock_alert.call_args[0][0]

    def test_buy_defers_and_reschedules_when_gap_pending(self):
        approval = _approval(action="ADD", price_at_sizing=108.0)

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client"), \
             patch("risk_manager.RiskManager") as mock_rm_cls, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("market_data.get_priced_quote", return_value=self._fresh_quote()), \
             patch("market_data.check_gap_confirmation",
                   return_value={"status": "pending", "gap_pct": 0.10, "retracement_pct": 0.2,
                                 "open_price": 110.0, "prior_close": 100.0, "current_price": 108.0}), \
             patch("market_data.is_market_hours", return_value=True), \
             patch("tasks.retry_deferred_entry") as mock_retry_task, \
             patch("tasks.stale_quote_fallback_shadow"), \
             patch("alerts._send") as mock_alert:
            mock_rm_cls.return_value.is_halted.return_value = False
            result = execution.execute_approved(approval, gap_retry_attempt=1)

        assert result is False
        mock_order.assert_not_called()
        mock_retry_task.apply_async.assert_called_once()
        assert mock_retry_task.apply_async.call_args.kwargs["args"] == [approval["id"], 2]
        assert "WAITING FOR CONFIRMATION" in mock_alert.call_args[0][0]

    def test_buy_gives_up_when_gap_pending_at_max_retries(self):
        """Bounded retry chain -- must not defer forever."""
        approval = _approval(action="ADD", price_at_sizing=108.0)

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client"), \
             patch("risk_manager.RiskManager") as mock_rm_cls, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("market_data.get_priced_quote", return_value=self._fresh_quote()), \
             patch("market_data.check_gap_confirmation",
                   return_value={"status": "pending", "gap_pct": 0.10, "retracement_pct": 0.2,
                                 "open_price": 110.0, "prior_close": 100.0, "current_price": 108.0}), \
             patch("market_data.is_market_hours", return_value=True), \
             patch("tasks.retry_deferred_entry") as mock_retry_task, \
             patch("tasks.stale_quote_fallback_shadow"), \
             patch("alerts._send") as mock_alert:
            mock_rm_cls.return_value.is_halted.return_value = False
            result = execution.execute_approved(approval, gap_retry_attempt=3)

        assert result is False
        mock_order.assert_not_called()
        mock_retry_task.apply_async.assert_not_called()
        assert "Gap Unconfirmed" in mock_alert.call_args[0][0]

    def _gap_raises(self, attempt, gap_patch=None):
        approval = _approval(action="ADD", price_at_sizing=108.0)
        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client"), \
             patch("risk_manager.RiskManager") as mock_rm_cls, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("market_data.get_priced_quote", return_value=self._fresh_quote()), \
             (gap_patch or patch("market_data.check_gap_confirmation", side_effect=RuntimeError("no bars"))), \
             patch("market_data.is_market_hours", return_value=True), \
             patch("tasks.retry_deferred_entry") as mock_retry_task, \
             patch("tasks.stale_quote_fallback_shadow"), \
             patch("alerts._send") as mock_alert:
            mock_rm_cls.return_value.is_halted.return_value = False
            result = execution.execute_approved(approval, gap_retry_attempt=attempt)
        assert result is False
        mock_order.assert_not_called()
        return mock_retry_task, mock_alert

    def test_buy_defers_when_gap_check_errors(self):
        """Audit 2026-10-28 14:53 #8: used to proceed with the BUY unchecked."""
        retry, _ = self._gap_raises(1)
        assert retry.apply_async.call_args.kwargs["args"][1] == 2

    def test_an_unreadable_gap_check_defers_like_an_error(self):
        """Professor M148: "unreadable" used to read as no_gap and buy."""
        unreadable = patch("market_data.check_gap_confirmation", return_value={"status": "unreadable"})
        retry, _ = self._gap_raises(1, unreadable)
        assert retry.apply_async.call_args.kwargs["args"][1] == 2

    def test_buy_skips_when_gap_check_keeps_erroring(self):
        retry, alert = self._gap_raises(3)
        retry.apply_async.assert_not_called()
        assert "Gap Check Failed" in alert.call_args[0][0]

    def test_sell_never_calls_gap_confirmation(self):
        approval = _approval(action="EXIT", shares_initial=100)
        position = MagicMock(qty=100.0)

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client") as mock_client, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("ibkr.cancel_stop_orders_for", return_value=0), \
             patch("market_data.get_priced_quote", return_value=self._fresh_quote(price=100.0)), \
             patch("market_data.check_gap_confirmation") as mock_gap, \
             patch("db.log_trade"), patch("db.log_order"), patch("db.delete_position_stop"), \
             patch("db.close_trade_outcome"), patch("db.log_trade_outcome"), \
             patch("alerts._send"), patch("alerts.send_trade_alert"):
            mock_client.return_value.get_open_position.return_value = position
            mock_order.return_value = {"order_id": 58, "fill_price": 100.0, "filled_qty": 100.0}
            result = execution.execute_approved(approval)

        assert result is True
        mock_gap.assert_not_called()


class TestCatalystTrackingPersistence:
    """2026-08-30, user request: catalyst description, expected-return
    target, and cited sources used to only live transiently in
    pending_approvals.analyst_json -- these tests guard that
    execute_approved actually promotes them into the log_trade_outcome
    call (which persists to trade_outcomes), not just that they exist
    somewhere in the approval dict."""

    def _fresh_quote(self, price=110.0):
        return {"price": price, "is_stale": False, "age_minutes": 1.0, "market_open": True}

    def _approval_with_analyst_json(self, analyst_json):
        return {
            "id": 1, "ticker": "NVDA", "action": "ADD", "conviction": 8,
            "thesis_bucket": "Accelerator", "stop_loss_price": 90.0,
            "risk_json": {"shares_initial": 100, "price_at_sizing": 108.0, "stop_loss_price": 90.0},
            "analyst_json": analyst_json,
        }

    def test_catalyst_and_expected_return_are_passed_through(self):
        analyst_json = {
            "catalyst": {"event": "Q3 earnings beat + raised guidance",
                          "date": "2026-11", "is_priced_in": False},
            "expected_return_pct": 28.5,
            "expected_downside_pct": -12.0,
            "thesis_summary": "AI datacenter demand still under-modeled by consensus.",
            "sources": [{"type": "news", "detail": "Reuters"}, {"type": "fundamentals_data", "detail": "Q2 beat"}],
            "source_count": 2,
        }
        approval = self._approval_with_analyst_json(analyst_json)

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client"), \
             patch("risk_manager.RiskManager") as mock_rm_cls, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("market_data.get_priced_quote", return_value=self._fresh_quote()), \
             patch("market_data.check_gap_confirmation",
                   return_value={"status": "confirmed", "gap_pct": 0.10, "retracement_pct": 0.1,
                                 "open_price": 110.0, "prior_close": 100.0, "current_price": 109.0}), \
             patch("market_data.is_market_hours", return_value=True), \
             patch("config.USE_BRACKET_ORDERS", False), \
             patch("db.log_trade"), patch("db.log_order", return_value=1), \
             patch("db.upsert_position_stop"), patch("db.set_stop_broker_order_id"), \
             patch("db.log_trade_outcome") as mock_log_outcome, \
             patch("alerts._send"), patch("alerts.send_trade_alert"):
            mock_rm_cls.return_value.is_halted.return_value = False
            mock_order.return_value = {"order_id": 1, "fill_price": 110.0, "filled_qty": 100.0}
            execution.execute_approved(approval)

        _, kwargs = mock_log_outcome.call_args
        assert kwargs["catalyst_event"] == "Q3 earnings beat + raised guidance"
        assert kwargs["catalyst_date"] == "2026-11"
        assert kwargs["catalyst_is_priced_in"] is False
        assert kwargs["expected_return_pct"] == 28.5
        assert kwargs["expected_downside_pct"] == -12.0
        assert kwargs["thesis_summary"] == "AI datacenter demand still under-modeled by consensus."
        assert kwargs["source_count"] == 2
        assert len(kwargs["sources"]) == 2

    def test_missing_catalyst_data_does_not_crash(self):
        # A stub recommendation (Ollama unavailable) has an empty/None
        # analyst_json in some paths -- this must not blow up execution.
        approval = self._approval_with_analyst_json({})

        with patch("ibkr.get_ib"), \
             patch("ibkr.get_client"), \
             patch("risk_manager.RiskManager") as mock_rm_cls, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("market_data.get_priced_quote", return_value=self._fresh_quote()), \
             patch("market_data.check_gap_confirmation",
                   return_value={"status": "confirmed", "gap_pct": 0.10, "retracement_pct": 0.1,
                                 "open_price": 110.0, "prior_close": 100.0, "current_price": 109.0}), \
             patch("market_data.is_market_hours", return_value=True), \
             patch("config.USE_BRACKET_ORDERS", False), \
             patch("db.log_trade"), patch("db.log_order", return_value=1), \
             patch("db.upsert_position_stop"), patch("db.set_stop_broker_order_id"), \
             patch("db.log_trade_outcome") as mock_log_outcome, \
             patch("alerts._send"), patch("alerts.send_trade_alert"):
            mock_rm_cls.return_value.is_halted.return_value = False
            mock_order.return_value = {"order_id": 1, "fill_price": 110.0, "filled_qty": 100.0}
            result = execution.execute_approved(approval)

        assert result is True
        _, kwargs = mock_log_outcome.call_args
        assert kwargs["catalyst_event"] is None
        assert kwargs["expected_return_pct"] is None
        assert kwargs["sources"] is None


class TestAddStopsWholePosition:
    """2026-10-27 (audit finding 5): an ADD used to overwrite entry_price with
    the add's fill and stop only the added shares."""

    def _run(self, prior, pos_qty=15, avg=105.0, new_stop=95.0, filled=5, fresh=None, action=None,
             status=None, cache_error=None, held_before=None, stops=()):
        """fresh: what the fresh reqPositions() read returns, (qty, avg_cost)
        or an exception; default the same as the portfolio cache. stops: the
        working SELL stops an ADD's stale-record branch reads
        (_old_stop_state); default none, the fresh-entry route."""
        client = MagicMock()
        if cache_error is not None:
            client.get_open_position.side_effect = cache_error
        else:
            client.get_open_position.return_value = MagicMock(qty=pos_qty, avg_entry_price=avg)
        fresh = (pos_qty, avg) if fresh is None else fresh
        fresh_kw = ({"side_effect": fresh} if isinstance(fresh, Exception) else {"return_value": fresh})
        # Queued rows (the shipped shadow rows: add_stop_qty, the stop guard)
        # are kept off the writer thread, which calls log_activity_direct on
        # its own schedule and would race the tests' direct-row mocks.
        with patch("db.get_position_stop", return_value=prior), \
             patch("ibkr.get_client", return_value=client), \
             patch("ibkr.get_fresh_stock_position", **fresh_kw) as fresh_read, \
             patch("db.log_activity_queued"), \
             patch("tasks._resting_sell_stops", return_value=list(stops)), \
             patch("tasks.manage_cancel_stop_orders_for") as cancel:
            result = execution._whole_position_stop("NVDA", new_stop, filled, status=status,
                                                    action=action, held_before=held_before)
        self.fresh_read = fresh_read
        return result, cancel

    def test_lagging_cache_on_an_add_is_corrected_by_the_fresh_read(self):
        """NVDA 2026-11-10: the portfolio cache still showed the pre-fill
        quantity, so a 1-share ADD to 1 held share got its own looser stop
        and the record was rewritten for the new share only."""
        with patch("db.log_activity_direct") as act:
            (stop, add), cancel = self._run({"stop_price": 163.68}, pos_qty=1, avg=183.39,
                                            new_stop=146.24, filled=1, fresh=(2.0, 174.98),
                                            action="ADD")
        assert stop == 163.68                 # never below the old stop
        assert add == (174.98, 2.0)           # the fresh read's quantity and cost
        cancel.assert_called_once_with("NVDA", stuck_out=[])
        act.assert_not_called()               # not a stale record

    def test_cache_without_the_ticker_on_an_add_uses_the_fresh_read(self):
        (stop, add), cancel = self._run({"stop_price": 98.0}, filled=5, fresh=(15.0, 104.0),
                                        action="ADD", cache_error=Exception("No open position in NVDA"))
        assert (stop, add) == (98.0, (104.0, 15.0))
        cancel.assert_called_once_with("NVDA", stuck_out=[])

    def test_cache_without_the_ticker_on_an_open_keeps_the_old_fallback(self):
        (stop, add), cancel = self._run({"stop_price": 98.0}, filled=5,
                                        cache_error=Exception("No open position in NVDA"), action="OPEN")
        assert (stop, add) == (95.0, None)
        cancel.assert_not_called()
        self.fresh_read.assert_not_called()

    def test_open_never_takes_the_fresh_read(self):
        """A partial fill can show more shares in a fresh read than the
        filled count; only an ADD is reclassified (review 15:2x #4)."""
        with patch("db.log_activity_direct") as act, patch("db.get_all_position_stops", return_value=[]):
            (stop, add), cancel = self._run({"stop_price": 98.0}, pos_qty=5, filled=5,
                                            fresh=(8.0, 100.0), action="OPEN")
        assert (stop, add) == (95.0, None)
        cancel.assert_not_called()
        self.fresh_read.assert_not_called()
        assert act.call_args.args[0] == "stale_record_at_entry"

    def test_short_fresh_read_is_not_an_add(self):
        with patch("db.log_activity_direct") as act, patch("db.get_all_position_stops", return_value=[]):
            (stop, add), cancel = self._run({"stop_price": 98.0}, pos_qty=1, filled=1,
                                            fresh=(-2.0, 50.0), action="ADD")
        assert (stop, add) == (95.0, None)
        cancel.assert_not_called()
        assert act.call_args.args[0] == "stale_record_at_entry"

    def test_fresh_read_equal_to_the_fill_is_a_stale_record(self):
        with patch("db.log_activity_direct") as act, patch("db.get_all_position_stops", return_value=[]):
            (stop, add), cancel = self._run({"stop_price": 98.0}, pos_qty=5, filled=5,
                                            fresh=(5.0, 100.0), action="ADD")
        assert (stop, add) == (95.0, None)
        assert act.call_args.args[4]["decision_basis"] == "post_fill_read"

    def test_fresh_read_without_a_cost_keeps_the_cache_cost(self):
        (stop, add), _ = self._run({"stop_price": 98.0}, pos_qty=5, avg=105.0, filled=5,
                                   fresh=(15.0, None), action="ADD")
        assert add == (105.0, 15.0)

    def test_fresh_read_without_any_cost_keeps_the_old_record(self):
        status = {}
        (stop, add), cancel = self._run({"stop_price": 98.0}, filled=5, fresh=(15.0, None), action="ADD",
                                        cache_error=Exception("No open position in NVDA"), status=status)
        assert (stop, add) == (95.0, None) and status.get("prior_unreadable") is True
        cancel.assert_not_called()

    def test_fresh_read_failure_keeps_the_old_record_and_stop(self):
        """Review 15:2x #1: a failed read must not let the caller write the
        new share's looser level over the record."""
        status = {}
        (stop, add), cancel = self._run({"stop_price": 98.0}, pos_qty=5, filled=5,
                                        fresh=TimeoutError("reqPositions"), action="ADD", status=status)
        assert (stop, add) == (95.0, None)
        assert status.get("prior_unreadable") is True
        assert "fresh position read" in status.get("unknown_reason", "")
        cancel.assert_not_called()

    def test_cache_showing_the_add_still_reads_fresh_and_agrees(self):
        (stop, add), _ = self._run({"stop_price": 98.0}, action="ADD")
        self.fresh_read.assert_called_once_with("NVDA")
        assert (stop, add) == (98.0, (105.0, 15.0))

    def test_cache_lagging_above_the_fill_is_corrected_by_the_fresh_read(self):
        """Review of 04ae: 5 held, ADD of 2, the cache still shows 5. The stop
        was sized for 5 and the 2 new shares went unstopped."""
        (stop, add), cancel = self._run({"stop_price": 98.0}, pos_qty=5, avg=100.0, filled=2,
                                        fresh=(7.0, 101.0), action="ADD")
        assert (stop, add) == (98.0, (101.0, 7.0))
        cancel.assert_called_once_with("NVDA", stuck_out=[])

    def test_fresh_read_below_the_cache_keeps_the_old_stop(self):
        """Review of 04af: a fresh read below the cache is ambiguous (a stale
        high cache, or a read that ended before the fill's row). Either count
        can leave shares bare after the cancel, so the old stop and record
        stay and only the filled shares get a stop."""
        status = {}
        (stop, add), cancel = self._run({"stop_price": 98.0}, pos_qty=15, filled=5,
                                        fresh=(10.0, 99.0), action="ADD", status=status)
        assert (stop, add) == (95.0, None) and status.get("prior_unreadable")
        cancel.assert_not_called()

    def test_fresh_read_showing_only_the_fill_keeps_the_old_stop(self):
        status = {}
        (stop, add), cancel = self._run({"stop_price": 98.0}, pos_qty=15, filled=5,
                                        fresh=(5.0, 99.0), action="ADD", status=status)
        assert (stop, add) == (95.0, None) and status.get("prior_unreadable")
        cancel.assert_not_called()

    @pytest.mark.parametrize("fresh", [(0.0, None), (1.0, 100.0)])
    def test_fresh_read_below_the_fill_is_not_trusted(self, fresh):
        status = {}
        (stop, add), cancel = self._run({"stop_price": 98.0}, pos_qty=7, filled=2, fresh=fresh,
                                        action="ADD", status=status)
        assert (stop, add) == (95.0, None) and status.get("prior_unreadable")
        cancel.assert_not_called()

    def test_pre_fill_fresh_snapshot_keeps_the_old_stop(self):
        """Cache 7 (correct), fill 2, fresh 5 (read ended before the fill's row)."""
        status = {}
        (stop, add), cancel = self._run({"stop_price": 98.0}, pos_qty=7, filled=2, fresh=(5.0, 100.0),
                                        action="ADD", status=status)
        assert (stop, add) == (95.0, None) and status.get("prior_unreadable")
        cancel.assert_not_called()

    def test_both_reads_at_the_pre_fill_count_keep_the_old_stop(self):
        """Third review of 04af: 5 held, ADD 2, cache and fresh read both 5."""
        status = {}
        (stop, add), cancel = self._run({"stop_price": 98.0}, pos_qty=5, filled=2, fresh=(5.0, 100.0),
                                        action="ADD", status=status, held_before=5.0)
        assert (stop, add) == (95.0, None) and status.get("prior_unreadable")
        assert "held before the order" in status["unknown_reason"]
        cancel.assert_not_called()

    def test_reads_that_include_the_fill_stop_the_whole_position(self):
        (stop, add), cancel = self._run({"stop_price": 98.0}, pos_qty=7, avg=101.0, filled=2,
                                        fresh=(7.0, 101.0), action="ADD", held_before=5.0)
        assert (stop, add) == (98.0, (101.0, 7.0))
        cancel.assert_called_once_with("NVDA", stuck_out=[])

    def test_unknown_held_before_skips_the_check(self):
        (stop, add), _ = self._run({"stop_price": 98.0}, pos_qty=5, filled=2, fresh=(5.0, 100.0),
                                   action="ADD", held_before=None)
        assert add == (105.0, 5.0)   # reads agree at 5: the old behaviour

    def test_held_before_order_reads_the_cache_and_never_raises(self):
        client = MagicMock()
        client.get_open_position.return_value = MagicMock(qty=3)
        with patch("ibkr.get_client", return_value=client):
            assert execution._held_before_order("NVDA") == 3.0
        client.get_open_position.side_effect = Exception("No open position in NVDA")
        with patch("ibkr.get_client", return_value=client):
            assert execution._held_before_order("NVDA") == 0.0   # flat, not unknown
        client.get_open_position.side_effect = ConnectionError("not connected")
        with patch("ibkr.get_client", return_value=client):
            assert execution._held_before_order("NVDA") is None

    def test_open_on_a_ticker_held_before_the_order_is_stopped_as_an_add(self):
        """Roadmap 04af: an OPEN that fills on a ticker already held (stale
        analyst view) with a lagging cache got a stop for the fill only."""
        with patch("db.log_activity_direct") as act:
            (stop, add), cancel = self._run({"stop_price": 163.68}, pos_qty=1, avg=183.39,
                                            new_stop=146.24, filled=1, fresh=(2.0, 174.98),
                                            action="OPEN", held_before=1.0)
        assert (stop, add) == (163.68, (174.98, 2.0))
        cancel.assert_called_once_with("NVDA", stuck_out=[])
        self.fresh_read.assert_called_once()
        act.assert_not_called()

    def test_open_on_a_held_ticker_with_reads_short_of_the_fill_keeps_the_old_stop(self):
        status = {}
        (stop, add), cancel = self._run({"stop_price": 98.0}, pos_qty=5, filled=2,
                                        fresh=(5.0, 100.0), action="OPEN", held_before=5.0,
                                        status=status)
        assert (stop, add) == (95.0, None)
        cancel.assert_not_called()
        assert status.get("prior_unreadable") is True

    def test_open_on_a_held_ticker_with_a_failed_fresh_read_keeps_the_old_stop(self):
        status = {}
        (stop, add), cancel = self._run({"stop_price": 98.0}, pos_qty=7, filled=2,
                                        fresh=ConnectionError("down"), action="OPEN",
                                        held_before=5.0, status=status)
        assert (stop, add) == (95.0, None)
        cancel.assert_not_called()
        assert status.get("prior_unreadable") is True

    def test_open_after_a_stop_fill_the_cache_had_not_dropped_is_a_fresh_entry(self):
        """Review 11-14 #1: 5 sold by a stop fill, the pre-order cache still at
        5, the record not yet deleted; an OPEN of 3 fills and both reads show
        3. That's a fresh entry over a leftover record, not an unknown add."""
        status = {}
        with patch("db.log_activity_direct") as act, patch("db.get_all_position_stops", return_value=[]):
            (stop, add), cancel = self._run({"stop_price": 98.0}, pos_qty=3, filled=3,
                                            fresh=(3.0, 100.0), action="OPEN", held_before=5.0,
                                            status=status)
        assert (stop, add) == (95.0, None)
        cancel.assert_not_called()
        assert not status.get("prior_unreadable")
        # With a status dict the caller writes the row after its stop work
        # (with the broker reads); the prior order id is read now, before
        # the caller's record write replaces it.
        act.assert_not_called()
        pending = status["stale_entry"]
        assert pending["over_leftover"] is True and pending["held_before"] == 5.0
        assert pending["post_fill_qty"] == 3.0 and pending["broker_qty"] == 3
        assert pending["prior_order_ref"] == (None, "ok")
        assert pending["decision_basis"] == "post_fill_read"

    def test_open_on_a_held_ticker_with_reads_at_the_pre_fill_count_equal_to_the_fill_stays_unknown(self):
        """5 held, OPEN of 5, both reads still 5: the old shares may be the
        ones showing. Not booked as fresh."""
        status = {}
        (stop, add), cancel = self._run({"stop_price": 98.0}, pos_qty=5, filled=5,
                                        fresh=(5.0, 100.0), action="OPEN", held_before=5.0,
                                        status=status)
        assert (stop, add) == (95.0, None)
        cancel.assert_not_called()
        assert status.get("prior_unreadable") is True

    @pytest.mark.parametrize("fresh", [(0.0, None), (1.0, 100.0)])
    def test_open_on_a_held_ticker_with_reads_below_the_fill_stays_unknown(self, fresh):
        """Second review 11-14: 5 held, OPEN of 2, the cache empty after a
        reconnect and a fresh read below the fill: not caught up, so not
        booked as a fresh entry over the record."""
        status = {}
        (stop, add), cancel = self._run({"stop_price": 98.0}, filled=2, fresh=fresh,
                                        action="OPEN", held_before=5.0, status=status,
                                        cache_error=Exception("No open position in NVDA"))
        assert (stop, add) == (95.0, None)
        cancel.assert_not_called()
        assert status.get("prior_unreadable") is True

    @pytest.mark.parametrize("held_before", [0.0, None])
    def test_open_with_nothing_held_before_never_takes_the_fresh_read(self, held_before):
        """A flat or unreadable pre-order count keeps an OPEN on the cache
        path (a still-filling OPEN can show more than its fill)."""
        with patch("db.log_activity_direct"), patch("db.get_all_position_stops", return_value=[]):
            (stop, add), cancel = self._run({"stop_price": 98.0}, pos_qty=5, filled=5,
                                            fresh=(8.0, 100.0), action="OPEN",
                                            held_before=held_before)
        assert (stop, add) == (95.0, None)
        cancel.assert_not_called()
        self.fresh_read.assert_not_called()

    @pytest.mark.parametrize("pos_qty,fresh", [(0, (0.0, None)), (0, (2.0, 100.0))])
    def test_known_holding_with_reads_at_or_below_the_fill_is_unknown(self, pos_qty, fresh):
        """Fourth review of 04af: 5 held before the order, the reads show at
        most the fill (cache emptied after a reconnect): don't book a fresh
        entry over the record."""
        status = {}
        (stop, add), cancel = self._run({"stop_price": 98.0}, pos_qty=pos_qty, filled=2, fresh=fresh,
                                        action="ADD", status=status, held_before=5.0)
        assert (stop, add) == (95.0, None) and status.get("prior_unreadable")
        cancel.assert_not_called()

    def test_nvda_11_13_after_the_dedupe(self):
        (stop, add), cancel = self._run({"stop_price": 146.24}, pos_qty=1, avg=186.96, filled=1,
                                        new_stop=137.15, fresh=(2.0, 193.70), action="ADD")
        assert (stop, add) == (146.24, (193.70, 2.0))
        cancel.assert_called_once_with("NVDA", stuck_out=[])

    def test_fresh_above_the_cache_without_a_fresh_cost_uses_the_cache_cost(self):
        (stop, add), _ = self._run({"stop_price": 98.0}, pos_qty=5, avg=100.0, filled=2,
                                   fresh=(7.0, None), action="ADD")
        assert add == (100.0, 7.0)

    def test_fresh_above_the_cache_with_no_cost_anywhere_is_unknown(self):
        status = {}
        (stop, add), cancel = self._run({"stop_price": 98.0}, filled=1, fresh=(2.0, None),
                                        action="ADD", status=status,
                                        cache_error=Exception("No open position in NVDA"))
        assert (stop, add) == (95.0, None) and status.get("prior_unreadable")
        cancel.assert_not_called()

    def test_failed_fresh_read_keeps_the_old_stop_even_with_the_cache_above_the_fill(self):
        """Third review of 04af: 5 held, ADD 2, cache lagging at 5, read times
        out: sizing from the cache left 2 shares bare after the cancel."""
        status = {}
        (stop, add), cancel = self._run({"stop_price": 98.0}, pos_qty=5, filled=2,
                                        fresh=RuntimeError("timeout"), action="ADD", status=status)
        assert (stop, add) == (95.0, None) and status.get("prior_unreadable")
        cancel.assert_not_called()

    def test_fresh_below_a_cache_that_is_not_above_the_fill_is_a_stale_entry(self):
        with patch("db.log_activity_direct") as act, patch("db.get_all_position_stops", return_value=[]):
            (stop, add), cancel = self._run({"stop_price": 98.0}, pos_qty=2, filled=2,
                                            fresh=(1.0, 100.0), action="ADD")
        assert (stop, add) == (95.0, None)
        cancel.assert_not_called()
        assert act.call_args.args[0] == "stale_record_at_entry"
    def test_add_stops_the_whole_position_at_the_tighter_stop(self):
        (stop, add), cancel = self._run({"stop_price": 98.0})
        assert stop == 98.0            # old stop was higher: never loosen
        assert add == (105.0, 15.0)    # avg cost, full quantity
        cancel.assert_called_once_with("NVDA", stuck_out=[])

    def test_add_raises_the_stop_when_the_new_one_is_higher(self):
        (stop, _), _ = self._run({"stop_price": 90.0}, new_stop=97.0)
        assert stop == 97.0

    def test_fresh_position_is_unchanged(self):
        (stop, add), cancel = self._run(None)
        assert (stop, add) == (95.0, None)
        cancel.assert_not_called()

    def test_stale_record_at_entry_is_recorded(self):
        """Audit 11-06 03:34 #5: a record exists but nothing was held before
        the fill. Unchanged stop handling, plus one log-only activity row."""
        from datetime import datetime, timezone
        opened = datetime(2026, 10, 1, tzinfo=timezone.utc)
        with patch("db.log_activity_direct", return_value=True) as act, \
             patch("db.get_all_position_stops",
                   return_value=[{"ticker": "AMD", "broker_order_id": 1},
                                 {"ticker": "NVDA", "broker_order_id": 4242}]):
            (stop, add), cancel = self._run({"stop_price": 98.0, "opened_at": opened, "entry_price": 110.0,
                                             "stop_method": "atr", "thesis_bucket": "Compounder"},
                                            pos_qty=5, filled=5)
        assert (stop, add) == (95.0, None)
        cancel.assert_not_called()
        stage, ticker, _, _, extra = act.call_args.args
        assert (stage, ticker) == ("stale_record_at_entry", "NVDA")
        assert extra["prior_opened_at"] == opened.isoformat() and extra["broker_qty"] == 5
        assert extra["prior_broker_order_id"] == 4242 and extra["prior_entry_price"] == 110.0
        assert extra["prior_order_read"] == "ok" and extra["decision_basis"] == "post_fill_read"

    def test_stale_record_row_survives_a_failed_order_id_read(self):
        with patch("db.log_activity_direct", return_value=True) as act, \
             patch("db.get_all_position_stops", side_effect=RuntimeError("pool exhausted")):
            self._run({"stop_price": 98.0}, pos_qty=5, filled=5)
        assert act.call_args.args[4]["prior_broker_order_id"] is None
        assert act.call_args.args[4]["prior_order_read"] == "error"

    def test_stale_record_row_failure_never_blocks_the_stop(self):
        with patch("db.log_activity_direct", side_effect=RuntimeError("db down")), \
             patch("db.get_all_position_stops", return_value=[]):
            (stop, add), _ = self._run({"stop_price": 98.0}, pos_qty=5, filled=5)
        assert (stop, add) == (95.0, None)

    def test_broker_lookup_failure_falls_back_to_added_shares_only(self):
        with patch("db.get_position_stop", return_value={"stop_price": 98.0}), \
             patch("ibkr.get_client", side_effect=RuntimeError("down")), \
             patch("tasks.manage_cancel_stop_orders_for") as cancel:
            assert execution._whole_position_stop("NVDA", 95.0, 5) == (95.0, None)
        cancel.assert_not_called()


class TestStopRestoredAfterFailedSell:
    """2026-10-27 (audit finding 8): a TRIM/EXIT whose order throws must not
    leave the position without a broker stop."""

    def test_stop_is_restored_for_the_held_quantity(self):
        client = MagicMock()
        client.get_open_position.return_value = MagicMock(qty=3)
        with patch("db.get_position_stop", return_value={"stop_price": 90.0}), \
             patch("db.set_stop_broker_order_id") as set_id, \
             patch("ibkr.get_client", return_value=client), \
             patch("ibkr.get_open_orders", return_value=[]), \
             patch("tasks.manage_stop_place", return_value={"order_id": 5}) as place, \
             patch("alerts._send") as send:
            execution._restore_stop_after_failed_sell("NVDA")
        place.assert_called_once_with("NVDA", 3.0, 90.0)
        set_id.assert_called_once_with("NVDA", 5, strict=True)
        send.assert_not_called()

    def test_alert_when_restore_fails(self):
        with patch("db.get_position_stop", return_value={"stop_price": 90.0}), \
             patch("ibkr.get_client", side_effect=RuntimeError("down")), \
             patch("tasks._queue_reprotect") as queued, \
             patch("alerts._send") as send:
            execution._restore_stop_after_failed_sell("NVDA")
        assert "UNPROTECTED" in send.call_args[0][0]
        queued.assert_called_once()  # A0653-5: retried, not left to a manual step


def test_log_trade_outcome_skips_a_second_row_for_the_same_approval():
    import db
    cur = MagicMock()
    cur.fetchone.return_value = (1,)
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"), \
         patch("yfinance.Ticker"):
        db.log_trade_outcome(approval_id=62, ticker="NVDA", action="OPEN", conviction=7,
                             bucket="Accelerator", entry_price=100.0)
    assert cur.execute.call_count == 1  # only the existence check, no INSERT
    conn.rollback.assert_called_once()


def test_close_trade_outcome_closes_every_open_row_for_the_ticker():
    """Professor C5: OPEN + ADD then EXIT used to close only the newest row."""
    import db
    cur = MagicMock()
    cur.fetchall.return_value = [(11, 100.0, None), (10, 90.0, None)]
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"), \
         patch("yfinance.Ticker"):
        assert db.close_trade_outcome("NVDA", exit_price=110.0) is True
    updated_ids = [c[0][1][-1] for c in cur.execute.call_args_list if c[0][0].startswith("UPDATE")]
    assert updated_ids == [11, 10]


def test_close_trade_outcome_records_the_exit_price_source():
    """Professor M119: fill vs quote is stored next to exit_price."""
    import db
    cur = MagicMock()
    cur.fetchall.return_value = [(11, 100.0, None)]
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"), \
         patch("yfinance.Ticker"):
        assert db.close_trade_outcome("NVDA", exit_price=110.0, exit_source="model_exit",
                                      exit_price_source="quote", exit_fill_at="T") is True
    upd = [c[0] for c in cur.execute.call_args_list if c[0][0].startswith("UPDATE")][0]
    assert "exit_price_source=%s" in upd[0] and upd[1][-5:] == ("model_exit", "quote", "T", None, 11)
    assert "exit_fill_at=%s" in upd[0]


@pytest.mark.parametrize("fill_at,source,stored", [("T", "receipt", "receipt"),
                                                   ("T", "execution", "execution"),
                                                   (None, "receipt", None)])
def test_close_trade_outcome_records_the_fill_time_source_only_with_a_fill_time(fill_at, source, stored):
    import db
    cur = MagicMock()
    cur.fetchall.return_value = [(11, 100.0, None)]
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"), \
         patch("yfinance.Ticker"):
        assert db.close_trade_outcome("NVDA", exit_price=110.0, exit_fill_at=fill_at,
                                      exit_fill_at_source=source) is True
    upd = [c[0] for c in cur.execute.call_args_list if c[0][0].startswith("UPDATE")][0]
    assert "exit_fill_at=%s, exit_fill_at_source=%s WHERE id=%s" in upd[0]
    assert upd[1][-3:] == (fill_at, stored, 11)
    assert (81, "ALTER TABLE trade_outcomes ADD COLUMN IF NOT EXISTS exit_fill_at_source VARCHAR(20);") \
        in db._MIGRATIONS


def test_backfill_never_overwrites_an_entry_time_snapshot():
    """Professor C6: the UPDATE only applies to rows with no catalyst snapshot."""
    import db
    cur = MagicMock()
    cur.fetchone.return_value = (5,)
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
        db.backfill_catalyst_outcome("NVDA", 7, "Accelerator", 100.0, None, "earnings", "2026-11-19",
                                     False, 10.0, -5.0, "thesis", [], 0)
    sql = cur.execute.call_args_list[-1][0][0]
    assert "catalyst_event IS NULL" in sql and "notes=CONCAT_WS" in sql


def test_log_signal_writes_env_model_and_provenance():
    """Professor M19: signals carries trading_env, model and provenance."""
    import db
    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
        db.log_signal("NVDA", "HOLD", 0.5, "r", model="m", provenance={"code_sha": "x"})
    sql, params = cur.execute.call_args[0]
    assert "trading_env, model, provenance" in sql
    assert params[4] == db.TRADING_ENV and params[5] == "m"


def test_manual_sell_not_sent_when_market_closed():
    with patch("ibkr.get_ib"), patch("ibkr.get_client") as client, \
         patch("ibkr.place_market_order") as order, \
         patch("tasks.manage_cancel_stop_orders_for") as cancel, \
         patch("db.get_state", return_value=None), \
         patch("market_data.is_market_hours", return_value=False):
        client.return_value.get_open_position.return_value = MagicMock(qty=5)
        r = execution.execute_manual("NVDA", "SELL", 5, "test")
    assert r["success"] is False and "Market is closed" in r["message"]
    order.assert_not_called(); cancel.assert_not_called()


def test_exit_not_sent_while_a_stop_is_still_resting():
    """Limitations audit 22:53 A2253-1: selling on top of a stop that could
    not be cancelled can short the account after an EXIT."""
    approval = _approval(action="EXIT", shares_initial=100)
    resting = [{"order_id": 4, "ticker": approval["ticker"], "action": "SELL",
                "order_type": "STP", "qty": 100.0, "stop_price": 90.0, "status": "Submitted"}]
    with patch("ibkr.get_ib"), patch("ibkr.get_client") as client, \
         patch("ibkr.place_market_order") as order, \
         patch("tasks.manage_cancel_stop_orders_for", side_effect=RuntimeError("stuck")), \
         patch("ibkr.get_open_orders", return_value=resting), \
         patch("ibkr.get_latest_price", return_value=100.0), \
         patch("market_data.get_priced_quote", return_value=None), \
         patch("alerts._send"):
        client.return_value.get_open_position.return_value = MagicMock(qty=100)
        assert execution.execute_approved(approval) is False
    order.assert_not_called()
    assert "stop still resting" in execution.last_outcome_reason()


def test_exit_not_sent_when_resting_stops_cannot_be_read():
    """Review of 73494d1: the cancel sees only this client's stops, so a
    read that fails (now a timeout, not a hang) must hold the EXIT even when
    the cancel went through."""
    approval = _approval(action="EXIT", shares_initial=100)
    with patch("ibkr.get_ib"), patch("ibkr.get_client") as client, \
         patch("ibkr.place_market_order") as order, \
         patch("tasks.manage_cancel_stop_orders_for", return_value=0) as cancel, \
         patch("ibkr.get_open_orders",
               side_effect=[[], TimeoutError("no reply"), TimeoutError("no reply")]) as read, \
         patch("execution._restore_stop_after_failed_sell") as restore, \
         patch("ibkr.get_latest_price", return_value=100.0), \
         patch("market_data.get_priced_quote", return_value=None), \
         patch("alerts._send") as send, \
         patch("tasks.retry_held_sell.apply_async") as sched:
        client.return_value.get_open_position.return_value = MagicMock(qty=100)
        assert execution.execute_approved(approval) is False
    order.assert_not_called()
    cancel.assert_called_once(); restore.assert_called_once()   # readable before, unreadable after
    assert read.call_count == 3                       # pre-read, then the post-cancel read and its retry
    assert execution.last_outcome_reason() == "skipped: resting stops unreadable, sell not sent"
    assert "could not be read" in send.call_args_list[0][0][0]
    sched.assert_called_once()


def test_resting_stop_read_is_retried_once():
    with patch("tasks._resting_sell_stops", side_effect=[TimeoutError("x"), [{"qty": 3.0}]]):
        assert execution._stops_still_resting("AMD") == 3.0
    with patch("tasks._resting_sell_stops", side_effect=TimeoutError("x")) as read:
        assert execution._stops_still_resting("AMD") is None
    assert read.call_count == 2


def test_restore_covers_only_shares_without_a_resting_stop():
    resting = [{"order_id": 4, "ticker": "AMD", "action": "SELL", "order_type": "STP",
                "qty": 60.0, "stop_price": 90.0, "status": "Submitted"}]
    with patch("db.get_position_stop", return_value={"stop_price": 90.0}), \
         patch("ibkr.get_client") as client, \
         patch("ibkr.get_open_orders", return_value=resting), \
         patch("tasks.manage_stop_place", return_value={"order_id": 9}) as place, \
         patch("db.set_stop_broker_order_id"):
        client.return_value.get_open_position.return_value = MagicMock(qty=100)
        execution._restore_stop_after_failed_sell("AMD")
    place.assert_called_once_with("AMD", 40.0, 90.0)


def test_restore_places_nothing_when_resting_stops_cannot_be_read():
    """A0053-2: unknown coverage used to count as 0 and stack a full stop."""
    with patch("db.get_position_stop", return_value={"stop_price": 90.0}), \
         patch("ibkr.get_client") as client, \
         patch("ibkr.get_open_orders", side_effect=RuntimeError("down")), \
         patch("tasks.manage_stop_place") as place, \
         patch("tasks._queue_reprotect") as queue, \
         patch("alerts._send") as send:
        client.return_value.get_open_position.return_value = MagicMock(qty=100)
        execution._restore_stop_after_failed_sell("AMD")
    place.assert_not_called()
    queue.assert_called_once_with("AMD", {"intent": "RESTORE"}, None)   # M131: the queue waits, then sizes
    assert "CHECK STOPS" in send.call_args[0][0] and "queued" in send.call_args[0][0]


def _manual_sell(reads):
    with patch("ibkr.get_ib"), patch("ibkr.get_client") as client, \
         patch("ibkr.place_market_order") as order, \
         patch("tasks.manage_cancel_stop_orders_for", return_value=0) as cancel, \
         patch("execution._stops_still_resting", side_effect=reads), \
         patch("execution._restore_stop_after_failed_sell") as restore, \
         patch("db.get_state", return_value=None), \
         patch("market_data.is_market_hours", return_value=True):
        client.return_value.get_open_position.return_value = MagicMock(qty=5)
        r = execution.execute_manual("NVDA", "SELL", 5, "test")
    order.assert_not_called()
    return r, cancel, restore


def test_manual_sell_unreadable_before_the_cancel_leaves_the_stop_in_place():
    """Professor M131: hold before cancelling, not after."""
    r, cancel, restore = _manual_sell([None])
    assert r["success"] is False and "left in place" in r["message"]
    cancel.assert_not_called(); restore.assert_not_called()


def test_manual_sell_not_sent_when_resting_stops_cannot_be_read_after_the_cancel():
    """Review of 73494d1: same hold as the EXIT path."""
    r, cancel, restore = _manual_sell([0.0, None])
    assert r["success"] is False and "could not be read" in r["message"]
    cancel.assert_called_once(); restore.assert_called_once_with("NVDA", floor=None)


def test_exit_unreadable_before_the_cancel_leaves_the_stop_in_place():
    """Professor M131."""
    approval = _approval(action="EXIT", shares_initial=100)
    with patch("ibkr.get_ib"), patch("ibkr.get_client") as client, \
         patch("ibkr.place_market_order") as order, \
         patch("tasks.manage_cancel_stop_orders_for") as cancel, \
         patch("execution._stops_still_resting", return_value=None), \
         patch("execution._restore_stop_after_failed_sell") as restore, \
         patch("ibkr.get_latest_price", return_value=100.0), \
         patch("market_data.get_priced_quote", return_value=None), \
         patch("alerts._send") as send, \
         patch("tasks.retry_held_sell.apply_async") as sched:
        client.return_value.get_open_position.return_value = MagicMock(qty=100)
        assert execution.execute_approved(approval) is False
    order.assert_not_called(); cancel.assert_not_called(); restore.assert_not_called()
    assert "left in place" in send.call_args[0][0]
    assert "stop left in place" in execution.last_outcome_reason()
    sched.assert_called_once()


def test_a_held_sell_schedules_one_retry_but_the_retry_does_not():
    """m127: the hold schedules retry_held_sell; a hold inside the retry doesn't."""
    approval = _approval(action="EXIT", shares_initial=100)
    for trigger, expect in (("auto", 1), ("held_sell_retry", 0)):
        with patch("ibkr.get_ib"), patch("ibkr.get_client") as client, \
             patch("ibkr.place_market_order"), patch("tasks.manage_cancel_stop_orders_for"), \
             patch("execution._stops_still_resting", return_value=None), \
             patch("ibkr.get_latest_price", return_value=100.0), \
             patch("market_data.get_priced_quote", return_value=None), \
             patch("alerts._send"), patch("tasks.retry_held_sell.apply_async") as sched:
            client.return_value.get_open_position.return_value = MagicMock(qty=100)
            assert execution.execute_approved(approval, trigger=trigger) is False
        assert sched.call_count == expect, trigger
        if expect:
            assert sched.call_args.kwargs["countdown"] == 300



def test_a_hold_after_the_cancel_also_schedules_the_retry():
    approval = _approval(action="EXIT", shares_initial=100)
    with patch("ibkr.get_ib"), patch("ibkr.get_client") as client, \
         patch("ibkr.place_market_order"), patch("tasks.manage_cancel_stop_orders_for"), \
         patch("execution._stops_still_resting", side_effect=[0.0, None]), \
         patch("execution._restore_stop_after_failed_sell"), \
         patch("ibkr.get_latest_price", return_value=100.0), \
         patch("market_data.get_priced_quote", return_value=None), \
         patch("alerts._send"), patch("tasks.retry_held_sell.apply_async") as sched:
        client.return_value.get_open_position.return_value = MagicMock(qty=100)
        assert execution.execute_approved(approval, trigger="auto") is False
    sched.assert_called_once()


def test_skipped_exit_restores_stops_the_cancel_already_took():
    """A0053-2: two stops, one cancelled and one stuck; the skipped EXIT
    puts the cancelled shares back under a stop."""
    approval = _approval(action="EXIT", shares_initial=100)
    stuck = [{"order_id": 4, "ticker": approval["ticker"], "action": "SELL",
              "order_type": "STP", "qty": 60.0, "stop_price": 90.0, "status": "Submitted"}]
    with patch("ibkr.get_ib"), patch("ibkr.get_client") as client, \
         patch("ibkr.place_market_order") as order, \
         patch("tasks.manage_cancel_stop_orders_for", return_value=1), \
         patch("ibkr.get_open_orders", return_value=stuck), \
         patch("ibkr.get_latest_price", return_value=100.0), \
         patch("market_data.get_priced_quote", return_value=None), \
         patch("db.get_position_stop", return_value={"stop_price": 90.0}), \
         patch("db.set_stop_broker_order_id"), \
         patch("tasks.manage_stop_place", return_value={"order_id": 9}) as place, \
         patch("alerts._send"):
        client.return_value.get_open_position.return_value = MagicMock(qty=100)
        assert execution.execute_approved(approval) is False
    order.assert_not_called()
    place.assert_called_once_with(approval["ticker"], 40.0, 90.0)


def test_unknown_stop_result_is_not_retried():
    """Professor C24: a lost reply may mean the stop is resting; a retry
    would stack a second one."""
    import db
    import inspect
    import tasks
    approval = _approval(action="OPEN", shares_initial=10)
    db_fns = {n: MagicMock(return_value=None) for n, f in vars(db).items()
              if inspect.isfunction(f) and not n.startswith("_") and f.__module__ == "db"}
    with patch.multiple("db", **db_fns), \
         patch("ibkr.get_ib"), patch("ibkr.get_client") as client, \
         patch("ibkr.place_market_order", return_value={"filled_qty": 10, "fill_price": 100.0,
                                                        "order_id": 1, "status": "Filled"}), \
         patch("ibkr.get_latest_price", return_value=100.0), \
         patch("market_data.get_priced_quote", return_value=dict(_FRESH)), \
         patch("tasks.manage_stop_place", side_effect=tasks.OrdersCallUnknown("x")) as place, \
         patch("alerts._send") as send:
        client.return_value.get_open_position.side_effect = Exception("No open position")
        client.return_value.get_all_positions.return_value = []
        execution.execute_approved(approval)
    assert place.call_count == 1
    assert any("STOP STATUS UNKNOWN" in c[0][0] for c in send.call_args_list)


def test_expired_stop_request_is_queued_not_retried():
    """A0453-3: a request the busy worker never picked up goes to the
    reprotect queue instead of three blocking retries."""
    import db
    import inspect
    import tasks
    approval = _approval(action="OPEN", shares_initial=10)
    db_fns = {n: MagicMock(return_value=None) for n, f in vars(db).items()
              if inspect.isfunction(f) and not n.startswith("_") and f.__module__ == "db"}
    with patch.multiple("db", **db_fns), \
         patch("ibkr.get_ib"), patch("ibkr.get_client") as client, \
         patch("ibkr.place_market_order", return_value={"filled_qty": 10, "fill_price": 100.0,
                                                        "order_id": 1, "status": "Filled"}), \
         patch("ibkr.get_latest_price", return_value=100.0), \
         patch("market_data.get_priced_quote", return_value=dict(_FRESH)), \
         patch("tasks.manage_stop_place", side_effect=tasks.OrdersCallExpired("x")) as place, \
         patch("tasks._queue_reprotect") as queued, \
         patch("alerts._send") as send:
        client.return_value.get_open_position.side_effect = Exception("No open position")
        client.return_value.get_all_positions.return_value = []
        execution.execute_approved(approval)
    assert place.call_count == 1
    queued.assert_called_once()
    assert any("STOP DELAYED" in c[0][0] for c in send.call_args_list)


def test_refused_stop_is_not_retried():
    """Professor run 11: a stop the broker layer refuses (short/flat, or
    position lag after the fill) isn't retried inline; it is queued."""
    import db
    import inspect
    import tasks
    approval = _approval(action="OPEN", shares_initial=10)
    db_fns = {n: MagicMock(return_value=None) for n, f in vars(db).items()
              if inspect.isfunction(f) and not n.startswith("_") and f.__module__ == "db"}
    with patch.multiple("db", **db_fns), \
         patch("ibkr.get_ib"), patch("ibkr.get_client") as client, \
         patch("ibkr.place_market_order", return_value={"filled_qty": 10, "fill_price": 100.0,
                                                        "order_id": 1, "status": "Filled"}), \
         patch("ibkr.get_latest_price", return_value=100.0), \
         patch("market_data.get_priced_quote", return_value=dict(_FRESH)), \
         patch("tasks.manage_stop_place", side_effect=__import__("ibkr").SellExceedsPosition("NVDA: refused")) as place, \
         patch("tasks._queue_reprotect") as queued, \
         patch("alerts._send") as send:
        client.return_value.get_open_position.side_effect = Exception("No open position")
        client.return_value.get_all_positions.return_value = []
        execution.execute_approved(approval)
    assert place.call_count == 1
    queued.assert_called_once()
    assert any("STOP REFUSED" in c[0][0] for c in send.call_args_list)
    assert not any("STOP DELAYED" in c[0][0] for c in send.call_args_list)  # M81: one alert


def test_lock_lost_stop_is_queued_and_failed_stop_queued_too():
    """m39: a lapsed ticker lock goes to the queue at once; a stop that fails
    all three attempts is queued as well as alerted."""
    import db
    import inspect
    import stop_lock
    approval = _approval(action="OPEN", shares_initial=10)
    db_fns = {n: MagicMock(return_value=None) for n, f in vars(db).items()
              if inspect.isfunction(f) and not n.startswith("_") and f.__module__ == "db"}
    for err, calls in ((stop_lock.LockLost("NVDA"), 1), (RuntimeError("boom"), 3)):
        with patch.multiple("db", **db_fns), \
             patch("ibkr.get_ib"), patch("ibkr.get_client") as client, \
             patch("ibkr.place_market_order", return_value={"filled_qty": 10, "fill_price": 100.0,
                                                            "order_id": 1, "status": "Filled"}), \
             patch("ibkr.get_latest_price", return_value=100.0), \
             patch("market_data.get_priced_quote", return_value=dict(_FRESH)), \
             patch("tasks.manage_stop_place", side_effect=err) as place, \
             patch("tasks._queue_reprotect") as queued, \
             patch("time.sleep"), \
             patch("alerts._send"):
            client.return_value.get_open_position.side_effect = Exception("No open position")
            client.return_value.get_all_positions.return_value = []
            execution.execute_approved(approval)
        assert place.call_count == calls
        queued.assert_called_once()


def test_buy_sends_the_share_count_the_room_check_allows():
    """Pre-pull review 10-29 #3: a cut from the execution-time cash check must
    reach the order and the stop, and a skip must stop the order."""
    approval = _approval(action="ADD", shares_initial=5, price_at_sizing=108.0)
    fresh = {"price": 110.0, "is_stale": False, "age_minutes": 1.0, "market_open": True}

    def run(room):
        with patch("ibkr.get_ib"), patch("ibkr.get_client"), \
             patch("risk_manager.RiskManager") as mock_rm_cls, \
             patch("ibkr.place_market_order") as mock_order, \
             patch("market_data.get_priced_quote", return_value=fresh), \
             patch("market_data.check_gap_confirmation", return_value={"status": "no_gap"}), \
             patch("market_data.is_market_hours", return_value=True), \
             patch("config.USE_BRACKET_ORDERS", False), \
             patch("execution._buy_room_at_execution", return_value=room), \
             patch("db.log_trade"), patch("db.log_order", return_value=1), \
             patch("db.upsert_position_stop"), patch("db.set_stop_broker_order_id"), \
             patch("db.log_trade_outcome"), patch("alerts._send"), \
             patch("alerts.send_trade_alert"):
            mock_rm_cls.return_value.is_halted.return_value = False
            mock_order.return_value = {"order_id": 1, "fill_price": 110.0, "filled_qty": room[0]}
            return execution.execute_approved(approval), mock_order

    result, order = run((2, None))
    assert result is True and order.call_args.args[2] == 2
    result, order = run((0, "not enough cash at execution under the per-trade cash limits"))
    assert result is False and not order.called


def test_buy_reservation_kept_when_the_order_call_raises():
    """Review 4 #6: place_market_order can raise after the order was sent
    (a disconnect while waiting for the fill), so its cash stays reserved."""
    approval = _approval(action="ADD", shares_initial=5, price_at_sizing=108.0)
    fresh = {"price": 110.0, "is_stale": False, "age_minutes": 1.0, "market_open": True}
    with patch("ibkr.get_ib"), patch("ibkr.get_client"), \
         patch("risk_manager.RiskManager") as mock_rm_cls, \
         patch("ibkr.place_market_order", side_effect=ConnectionError("lost")), \
         patch("market_data.get_priced_quote", return_value=fresh), \
         patch("market_data.check_gap_confirmation", return_value={"status": "no_gap"}), \
         patch("market_data.is_market_hours", return_value=True), \
         patch("config.USE_BRACKET_ORDERS", False), \
         patch("execution._buy_room_at_execution", return_value=(2, None)), \
         patch("execution._release_buy") as release, \
         patch("db.log_trade"), patch("db.log_order", return_value=1), \
         patch("alerts._send"), patch("alerts.send_trade_alert"):
        mock_rm_cls.return_value.is_halted.return_value = False
        try:
            execution.execute_approved(approval)
        except ConnectionError:
            pass
    release.assert_not_called()


def test_entry_stop_keeps_its_distance_below_a_lower_fill():
    """Review 5 #1: sized at a $106 pre-market print with a $101 stop, filled at
    $99.50: the stop must not sit above the fill."""
    from execution import _stop_anchored_to_fill as anchor
    assert anchor("X", 101.0, 106.0, 99.5) == round(99.5 * 101 / 106, 2) < 99.5
    assert anchor("X", 95.0, 100.0, 100.2) == 95.0        # fill at or above sizing: unchanged
    assert anchor("X", 95.0, 100.0, 97.0) == 95.0         # still safely below the fill: kept
    assert anchor("X", 99.7, 100.0, 99.6) < 99.6          # tight structural stop above the fill
    assert anchor("X", 98.8, 100.0, 99.6) <= 98.8         # never tightened
    assert anchor("X", 95.0, None, 90.0) == 95.0          # unknown sizing price: unchanged


def test_manual_buy_gets_a_fallback_stop_when_atr_fails():
    """Professor M107: a failed calculate_stop left a manual buy with no stop."""
    with patch("ibkr.get_client"), patch("risk_manager.RiskManager") as rm_cls, \
         patch("market_data.get_priced_quote", return_value={"price": 100.0}), \
         patch("ibkr.place_market_order", return_value={"order_id": 1, "fill_price": 100.0, "filled_qty": 2}), \
         patch("db.log_trade"), patch("db.upsert_position_stop") as upsert, \
         patch("db.set_stop_broker_order_id"), patch("tasks.manage_stop_place", return_value={"order_id": 9}), \
         patch("alerts._send") as alert:
        rm_cls.return_value.is_halted.return_value = False
        rm_cls.return_value.calculate_stop.side_effect = RuntimeError("no bars")
        r = execution.execute_manual("ZZZ", "BUY", 2, "test")
    assert r["success"] and r["stop_price"] == 92.0
    assert upsert.call_args.kwargs["stop_price"] == 92.0 and alert.called


def _manual_buy(fill_price, quote=100.0):
    with patch("ibkr.get_client"), patch("risk_manager.RiskManager") as rm_cls, \
         patch("market_data.get_priced_quote", return_value={"price": quote}), \
         patch("ibkr.place_market_order", return_value={"order_id": 1, "fill_price": fill_price, "filled_qty": 2}), \
         patch("ibkr.get_latest_price", return_value=None), \
         patch("db.log_trade"), patch("db.upsert_position_stop") as upsert, \
         patch("db.set_stop_broker_order_id"), patch("tasks.manage_stop_place", return_value={"order_id": 9}), \
         patch("tasks.open_manual_action") as action, patch("alerts._send") as alert:
        rm_cls.return_value.is_halted.return_value = False
        rm_cls.return_value.calculate_stop.side_effect = RuntimeError("no bars")
        try:
            r = execution.execute_manual("ZZZ", "BUY", 2, "test")
        except Exception:
            r = None
    return r, upsert, action, alert


def test_manual_buy_nan_fill_alerts_unprotected_not_nan_stop():
    r, upsert, action, alert = _manual_buy(float("nan"))
    assert not upsert.called and action.called and alert.called


def test_manual_buy_fallback_stop_never_above_the_quote():
    r, upsert, action, alert = _manual_buy(120.0, quote=100.0)    # stale fill 20% above the quote
    assert upsert.call_args.kwargs["stop_price"] == 92.0          # 8% under the quote, not 110.4


def test_manual_orders_get_an_orders_row():
    """Professor M108: an unfilled manual BUY wrote no orders row, so a late
    fill was never reconciled; a part fill stays 'partial' for the rest."""
    def run(result):
        with patch("ibkr.get_client"), patch("risk_manager.RiskManager") as rm_cls, \
             patch("market_data.get_priced_quote", return_value={"price": 100.0}), \
             patch("ibkr.place_market_order", return_value=result), \
             patch("db.log_trade"), patch("db.log_order", return_value=5) as log_order, \
             patch("db.update_order_fill") as fill, patch("db.upsert_position_stop"), \
             patch("db.set_stop_broker_order_id"), \
             patch("tasks.manage_stop_place", return_value={"order_id": 9}), patch("alerts._send"):
            rm_cls.return_value.is_halted.return_value = False
            rm_cls.return_value.calculate_stop.return_value = (92.0, "ATR")
            r = execution.execute_manual("ZZZ", "BUY", 3, "test")
        return r, log_order, fill
    r, log_order, fill = run({"order_id": 77, "filled_qty": 0, "status": "Submitted"})
    assert not r["success"] and "reconciled automatically" in r["message"]
    kw = log_order.call_args.kwargs
    assert kw["status"] == "unconfirmed" and kw["intent"] == "MANUAL_ADD" and kw["broker_order_id"] == 77
    assert kw.get("decision_price") is None and not fill.called
    r, log_order, fill = run({"order_id": 78, "fill_price": 100.0, "filled_qty": 2})
    assert r["success"] and log_order.call_args.kwargs["status"] == "submitted"
    fill.assert_called_once_with(5, 100.0, 2.0, "partial", filled_at=None, filled_at_source=None,
                                 fill_time_complete=None, connect_retry=False)


def test_manual_buy_intent_says_open_when_nothing_held():
    with patch("ibkr.get_client") as client, patch("risk_manager.RiskManager") as rm_cls, \
         patch("market_data.get_priced_quote", return_value={"price": 100.0}), \
         patch("ibkr.place_market_order", return_value={"order_id": 77, "filled_qty": 0}), \
         patch("db.log_order", return_value=5) as log_order:
        client.return_value.get_open_position.side_effect = Exception("No open position in ZZZ")
        rm_cls.return_value.is_halted.return_value = False
        execution.execute_manual("ZZZ", "BUY", 3, "test")
    assert log_order.call_args.kwargs["intent"] == "MANUAL_OPEN"


def test_log_trade_stores_null_not_zero_and_the_price_source():
    """Professor M109: a 0.0 fallback price reached trades as if real."""
    import db
    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    with patch("db._writer_conn", return_value=conn), patch("db._put_conn"):
        db.log_trade("ZZZ", "BUY", 2, 0.0, "test", price_source="quote")
        args = cur.execute.call_args.args[1]
        assert args[4] is None and args[6] == "none"
        db.log_trade("ZZZ", "BUY", 2, 101.5, "test", price_source="fill")
        args = cur.execute.call_args.args[1]
        assert args[4] == 101.5 and args[6] == "fill"


def test_manual_trade_records_quote_as_price_source():
    with patch("ibkr.get_client"), patch("risk_manager.RiskManager") as rm_cls, \
         patch("market_data.get_priced_quote", return_value={"price": 100.0}), \
         patch("ibkr.place_market_order", return_value={"order_id": 1, "filled_qty": 2}), \
         patch("ibkr.get_latest_price", return_value=100.0), \
         patch("db.log_trade") as log_trade, patch("db.log_order", return_value=5), \
         patch("db.upsert_position_stop"), patch("db.set_stop_broker_order_id"), \
         patch("tasks.manage_stop_place", return_value={"order_id": 9}), patch("alerts._send"):
        rm_cls.return_value.is_halted.return_value = False
        rm_cls.return_value.calculate_stop.return_value = (92.0, "ATR")
        execution.execute_manual("ZZZ", "BUY", 2, "test")
    assert log_trade.call_args.kwargs["price_source"] == "quote"


def test_null_trade_price_reads_back_and_prints():
    """Professor M116: a NULL price (73d8150) broke float() in
    get_recent_trades, which blanked every trade on the dashboard and in chat."""
    import db
    import chat_assistant
    cur = MagicMock()
    cur.fetchall.return_value = [("ZZZ", "BUY", 2, None, "2026-10-30", "test", "none")]
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
        rows = db.get_recent_trades(5)
    assert rows[0]["price"] is None and rows[0]["price_source"] == "none"
    with patch("db.get_recent_trades", return_value=rows):
        assert "price unknown" in chat_assistant._tool_get_trade_history({})


def test_manual_add_keeps_the_stop_and_protects_the_whole_position():
    """Professor M115: a manual ADD overwrote the stop record with a fresh
    stop and placed it for the new shares only."""
    with patch("ibkr.get_client") as client, patch("risk_manager.RiskManager") as rm_cls, \
         patch("market_data.get_priced_quote", return_value={"price": 100.0}), \
         patch("ibkr.place_market_order", return_value={"order_id": 1, "fill_price": 100.0, "filled_qty": 2}), \
         patch("db.log_trade"), patch("db.log_order", return_value=5), patch("db.update_order_fill"), \
         patch("db.get_position_stop", return_value={"stop_price": 95.0}), \
         patch("db.upsert_position_stop") as upsert, patch("tasks.manage_stop_place") as place, \
         patch("tasks._reprotect_after_late_sell", return_value=True) as reprotect, patch("alerts._send"):
        client.return_value.get_open_position.return_value = MagicMock(qty=5)
        rm_cls.return_value.is_halted.return_value = False
        r = execution.execute_manual("ZZZ", "BUY", 2, "test")
    assert r["success"] and r["stop_price"] == 95.0
    assert not upsert.called and not place.called and reprotect.called


def _manual_add_unconfirmed(outcome):
    def reprotect(*a, outcome_out=None, **k):
        outcome_out.update(outcome)
        return False
    with patch("ibkr.get_client") as client, patch("risk_manager.RiskManager") as rm_cls, \
         patch("market_data.get_priced_quote", return_value={"price": 100.0}), \
         patch("ibkr.place_market_order", return_value={"order_id": 1, "fill_price": 100.0, "filled_qty": 2}), \
         patch("db.log_trade"), patch("db.log_order", return_value=5), patch("db.update_order_fill"), \
         patch("db.get_position_stop", return_value={"stop_price": 95.0}), \
         patch("db.upsert_position_stop"), patch("tasks.manage_stop_place"), \
         patch("tasks._reprotect_after_late_sell", side_effect=reprotect), \
         patch("tasks._queue_reprotect") as queued, patch("tasks.open_manual_action") as action, \
         patch("alerts._send") as send:
        client.return_value.get_open_position.return_value = MagicMock(qty=5)
        rm_cls.return_value.is_halted.return_value = False
        execution.execute_manual("ZZZ", "BUY", 2, "test")
    assert queued.called and action.called
    return [c.args[0] for c in send.call_args_list]


def test_manual_add_while_the_old_stop_rests_says_not_yet_resized():
    """5 held before the ADD of 2, the old stop covers all 5."""
    texts = _manual_add_unconfirmed({"cover": 5.0})
    assert any(t.startswith("⚠️ STOP NOT YET RESIZED — ZZZ") and "the old stop still rests" in t
               and "covers 5 of 7 shares" in t for t in texts)
    assert not any("UNPROTECTED" in t for t in texts)


@pytest.mark.parametrize("cover", [0.0, 1.0, 4.0])
def test_manual_add_with_an_old_stop_short_of_the_old_position_is_unprotected(cover):
    """A resting stop that doesn't cover the shares held before the ADD (5)
    leaves more than the added shares bare: the 🚨 text."""
    texts = _manual_add_unconfirmed({"cover": cover})
    assert any(t.startswith("🚨 UNPROTECTED POSITION — ZZZ") for t in texts)
    assert not any("NOT YET RESIZED" in t for t in texts)


def test_manual_add_with_the_stop_unconfirmed_is_unprotected():
    texts = _manual_add_unconfirmed({})
    assert any(t.startswith("🚨 UNPROTECTED POSITION — ZZZ") for t in texts)


def test_manual_fill_without_a_price_still_marks_the_order_filled():
    """Professor run 17: a fill confirmed without a price left the orders row
    'submitted'."""
    with patch("ibkr.get_client") as client, patch("risk_manager.RiskManager") as rm_cls, \
         patch("market_data.get_priced_quote", return_value={"price": 100.0}), \
         patch("ibkr.place_market_order", return_value={"order_id": 1, "filled_qty": 2}), \
         patch("ibkr.get_latest_price", return_value=100.0), \
         patch("db.log_trade"), patch("db.log_order", return_value=5), \
         patch("db.update_order_fill") as fill, patch("db.upsert_position_stop"), \
         patch("db.set_stop_broker_order_id"), \
         patch("tasks.manage_stop_place", return_value={"order_id": 9}), patch("alerts._send"):
        client.return_value.get_open_position.side_effect = Exception("No open position in ZZZ")
        rm_cls.return_value.is_halted.return_value = False
        rm_cls.return_value.calculate_stop.return_value = (92.0, "ATR")
        execution.execute_manual("ZZZ", "BUY", 2, "test")
    fill.assert_called_once_with(5, None, 2.0, "filled", filled_at=None, filled_at_source=None,
                                 fill_time_complete=None, connect_retry=False)


def test_portfolio_updates_are_dropped_from_the_ib_async_log_but_order_status_is_kept():
    import logging
    import ibkr
    f = ibkr._DropPortfolioUpdates()
    rec = lambda m: logging.LogRecord("ib_async.wrapper", logging.INFO, "", 0, m, None, None)
    assert not f.filter(rec("updatePortfolio: PortfolioItem(...)"))
    assert f.filter(rec("orderStatus: Trade(...)"))


@pytest.mark.parametrize("trigger, label", [
    ("auto", "auto-executed"),
    ("telegram", "approved via Telegram"),
    ("auto_retry", "executed on a deferred retry"),
    ("held_sell_retry", "executed on a held-sell retry"),
])
def test_every_execution_trigger_has_its_own_reason_label(trigger, label):
    """Professor M134: retries used to read "approved via Telegram"."""
    assert execution._TRIGGER_LABELS[trigger] == label
    assert len(set(execution._TRIGGER_LABELS.values())) == len(execution._TRIGGER_LABELS)


def test_untracked_order_without_ids_is_alerted_once_not_reinserted():
    """Review: a saved row with neither perm id nor order id can't be matched
    to an existing row, so every cycle would insert it again."""
    import json
    import tasks
    states = {}
    with patch("db.get_state", side_effect=lambda k, d=None: states.get(k, d)), \
         patch("db.set_state", side_effect=lambda k, v: states.__setitem__(k, v)):
        assert tasks._save_untracked_order({"ticker": "NVDA", "side": "BUY", "qty": 3,
                                            "status": "unconfirmed"})
    with patch("db.get_state", side_effect=lambda k, d=None: states.get(k, d)), \
         patch("db.set_state", side_effect=lambda k, v: states.__setitem__(k, v)), \
         patch("db.order_row_exists", return_value=False), \
         patch("db.log_order", return_value=12) as log_order, \
         patch("alerts._send") as alert:
        tasks._retry_untracked_orders()
        tasks._retry_untracked_orders()
    log_order.assert_not_called()
    assert alert.call_count == 1 and "ORDER UNTRACKED" in alert.call_args.args[0]
    assert json.loads(states["untracked_orders"]) == {}


def test_failed_unconfirmed_order_row_is_kept_for_reconcile_and_alerted():
    """Audit 2026-11-02 #7: log_order returning -1 on the 'unconfirmed' row
    was ignored, so a late fill stayed invisible to reconcile. Now it is
    saved for reconcile and alerted once (db.log_order owns the spill, and
    its generic DB alert is held off); reconcile then writes the row
    exactly once."""
    import json
    import db
    import stop_lock
    import tasks
    approval = _approval(action="OPEN", shares_initial=10, stop_loss_price=90.0)
    states = {}

    def failing_log_order(**row):
        db._record_write_failure("log_order", RuntimeError("insert failed"), row)   # as db does
        return -1
    with patch("ibkr.get_ib"), \
         patch("ibkr.get_client", return_value=MagicMock()), \
         patch("ibkr.place_market_order",
               return_value={"order_id": 31, "perm_id": 3100, "fill_price": None,
                             "filled_qty": 0.0, "status": "Submitted"}), \
         patch("ibkr.get_latest_price", return_value=100.0), \
         patch("market_data.get_priced_quote", return_value=dict(_FRESH)), \
         patch("config.USE_BRACKET_ORDERS", False), \
         patch("db.log_order", side_effect=failing_log_order) as log_order, \
         patch("db._spill") as spill, \
         patch("db.log_activity_queued"), \
         patch("db.get_state", side_effect=lambda k, d=None: states.get(k, d)), \
         patch("db.set_state", side_effect=lambda k, v: states.__setitem__(k, v)), \
         patch("tasks.open_manual_action"), \
         patch("alerts._send") as alert, patch("alerts.send_trade_alert"):
        execution.execute_approved(approval)
    unconfirmed = [c for c in log_order.call_args_list if c.kwargs.get("status") == "unconfirmed"]
    assert len(unconfirmed) == 1                       # reconcile is the retry
    spill.assert_called_once()                         # db.log_order's own spill only
    alerts = [c.args[0] for c in alert.call_args_list]
    assert sum("ORDER UNTRACKED" in a for a in alerts) == 1
    assert not any("DB WRITE FAILED" in a for a in alerts)
    keys = list(stop_lock._redis().scan_iter("helios:untracked_order:*"))
    assert len(keys) == 1 and "3100" in keys[0]
    assert len(json.loads(states["untracked_orders"])) == 1

    with patch("db.order_row_exists", return_value=False), \
         patch("db.log_order", return_value=12) as log_order, \
         patch("db.get_state", side_effect=lambda k, d=None: states.get(k, d)), \
         patch("db.set_state", side_effect=lambda k, v: states.__setitem__(k, v)):
        tasks._retry_untracked_orders()
        tasks._retry_untracked_orders()                # nothing left: no second row
    log_order.assert_called_once()
    assert log_order.call_args.kwargs["status"] == "unconfirmed"
    assert log_order.call_args.kwargs["perm_id"] == 3100
    assert not list(stop_lock._redis().scan_iter("helios:untracked_order:*"))
    assert json.loads(states["untracked_orders"]) == {}


class TestLateBuyStaleRecord:
    """Professor m586: reconcile's late BUYs also record stale_record_at_entry,
    and _late_buy_is_fresh returns what the old inline condition did."""

    def _run(self, rec, action):
        import tasks
        with patch("db.get_position_stop", return_value=rec), \
             patch("execution._record_stale_entry") as stale:
            return tasks._late_buy_is_fresh("NVDA", 5, action, "reconcile"), stale

    def test_no_record_is_fresh_and_writes_no_row(self):
        fresh, stale = self._run(None, "OPEN")
        assert fresh is True and not stale.called

    def test_leftover_record_on_an_open_is_fresh_and_recorded(self):
        rec = {"stop_price": 98.0}
        fresh, stale = self._run(rec, "OPEN")
        assert fresh is True
        stale.assert_called_once_with("NVDA", rec, 5, None, path="reconcile", decision_basis="approval_action")

    def test_record_on_an_add_is_kept_and_writes_no_row(self):
        fresh, stale = self._run({"stop_price": 98.0}, "ADD")
        assert fresh is False and not stale.called

    def test_manual_late_buy_records_the_broker_read(self):
        import tasks
        client = MagicMock()
        client.get_all_positions.return_value = [MagicMock(symbol="NVDA", qty=5)]
        with patch("db.get_position_stop", return_value={"stop_price": 98.0}), \
             patch("ibkr.get_client", return_value=client), \
             patch("execution._record_stale_entry") as stale:
            assert tasks._late_buy_is_fresh("NVDA", 5, None, "reconcile_manual") is True
        assert stale.call_args.args[3] == 5.0 and stale.call_args.kwargs == {"path": "reconcile_manual", "decision_basis": "position_read"}

    def test_unreadable_record_on_an_add_is_kept(self, caplog):
        import tasks
        with patch("db.get_position_stop", side_effect=RuntimeError("pool exhausted")), \
             patch("execution._record_stale_entry") as stale, caplog.at_level("WARNING"):
            assert tasks._late_buy_is_fresh("NVDA", 5, "ADD", "reconcile") is False
        assert not stale.called and "keeping any existing record" in caplog.text

    def test_unreadable_record_on_an_open_or_no_action_is_written_fresh(self, caplog):
        """Professor 58c: a late OPEN must still get a record and a stop."""
        import tasks
        for action in ("OPEN", None):
            with patch("db.get_position_stop", side_effect=RuntimeError("pool exhausted")), \
                 patch("execution._record_stale_entry") as stale, caplog.at_level("WARNING"):
                assert tasks._late_buy_is_fresh("NVDA", 5, action, "reconcile") is True
            assert not stale.called
        assert "writing it as a fresh position" in caplog.text

    def test_row_carries_the_path(self):
        with patch("db.log_activity_direct", return_value=True) as act, \
             patch("db.get_all_position_stops", return_value=[]):
            execution._record_stale_entry("NVDA", {"stop_price": 98.0}, 5, None, path="reconcile")
        extra = act.call_args.args[4]
        assert extra["path"] == "reconcile" and extra["broker_qty"] is None


class TestNoteStaleRecord:
    """Professor m586: the bracket and manual BUY paths also record
    stale_record_at_entry, decided as on the late-fill path."""

    def _run(self, rec, action, positions=None, **kw):
        client = MagicMock()
        client.get_all_positions.return_value = positions or []
        with patch("db.get_position_stop", return_value=rec), \
             patch("ibkr.get_client", return_value=client), \
             patch("execution._record_stale_entry") as stale:
            execution._note_stale_record("NVDA", 5, action, **kw)
        return stale

    def test_no_record_writes_no_row(self):
        assert not self._run(None, "OPEN", path="bracket").called

    def test_leftover_record_on_an_open_is_recorded(self):
        rec = {"stop_price": 98.0}
        stale = self._run(rec, "OPEN", path="bracket")
        stale.assert_called_once_with("NVDA", rec, 5, None, path="bracket", decision_basis="approval_action",
                                      held_before=None, read_broker=False)

    def test_add_writes_no_row(self):
        assert not self._run({"stop_price": 98.0}, "ADD", path="bracket").called

    def test_manual_open_names_the_pre_order_read(self):
        stale = self._run({"stop_price": 98.0}, "OPEN", path="manual", decision_basis="pre_order_read")
        assert stale.call_args.kwargs == {"path": "manual", "decision_basis": "pre_order_read",
                                          "held_before": None, "read_broker": False}

    def test_no_action_falls_back_to_the_position_read(self):
        stale = self._run({"stop_price": 98.0}, None, positions=[MagicMock(symbol="NVDA", qty=5)],
                          path="manual")
        assert stale.call_args.args[3] == 5.0
        assert stale.call_args.kwargs == {"path": "manual", "decision_basis": "position_read",
                                          "held_before": None, "read_broker": False}

    def test_no_action_with_more_held_than_the_fill_writes_no_row(self):
        assert not self._run({"stop_price": 98.0}, None, positions=[MagicMock(symbol="NVDA", qty=12)],
                             path="manual").called

    def test_unreadable_record_writes_no_row_and_never_raises(self, caplog):
        with patch("db.get_position_stop", side_effect=RuntimeError("pool exhausted")), \
             patch("execution._record_stale_entry") as stale, caplog.at_level("WARNING"):
            execution._note_stale_record("NVDA", 5, "OPEN", path="bracket")
        assert not stale.called and "stale-record check skipped" in caplog.text

    def test_a_failure_inside_never_raises(self):
        with patch("db.get_position_stop", return_value={"stop_price": 98.0}), \
             patch("tasks._held_before_fill", side_effect=RuntimeError("boom")):
            execution._note_stale_record("NVDA", 5, "OPEN", path="bracket")


class TestFreshStockPosition:
    def _pos(self, sym, qty, avg, sec="STK"):
        from types import SimpleNamespace
        return SimpleNamespace(contract=SimpleNamespace(symbol=sym, secType=sec), position=qty, avgCost=avg)

    def test_sums_the_symbol_and_weights_cost(self):
        import ibkr
        rows = [self._pos("NVDA", 1, 183.39), self._pos("NVDA", 1, 166.57), self._pos("AMD", 3, 100.0),
                self._pos("NVDA", 2, 1.0, sec="OPT")]
        with patch("ibkr.get_ib"), patch("ibkr._bounded_req", return_value=rows):
            qty, cost = ibkr.get_fresh_stock_position("NVDA")
        assert qty == 2.0 and cost == pytest.approx(174.98)

    def test_not_held(self):
        import ibkr
        with patch("ibkr.get_ib"), patch("ibkr._bounded_req", return_value=[self._pos("AMD", 3, 100.0)]):
            assert ibkr.get_fresh_stock_position("NVDA") == (0.0, None)

    def test_missing_cost_is_none(self):
        import ibkr
        with patch("ibkr.get_ib"), patch("ibkr._bounded_req", return_value=[self._pos("NVDA", 2, None)]):
            assert ibkr.get_fresh_stock_position("NVDA") == (2.0, None)


class TestPriorUnreadAlertReason:
    def test_reason_names_the_cause(self):
        sent, actions = [], []
        with patch("alerts._send", side_effect=lambda t: sent.append(t)), \
             patch("tasks.open_manual_action", side_effect=lambda t, msg, **k: actions.append(msg)):
            execution._alert_prior_stop_unread("NVDA", 1, 146.24, "placed", {"stop_price": 163.68},
                                               reason="a fresh position read failed")
        assert "When this BUY filled, a fresh position read failed" in sent[0]
        assert "a fresh position read failed" in actions[0]

    def test_default_reason_is_the_unreadable_record(self):
        sent = []
        with patch("alerts._send", side_effect=lambda t: sent.append(t)), patch("tasks.open_manual_action"):
            execution._alert_prior_stop_unread("NVDA", 1, 146.24, "placed", "unknown")
        assert "the prior stop record could not be read" in sent[0]
