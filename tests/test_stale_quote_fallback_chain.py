"""End to end through the retry chain (limitations audit 2026-12-06 15:23
#6): the Yahoo fallback on a gapped name at the open. Each step runs
execute_approved with the counters the previous step scheduled, the clock
and the Yahoo bars moving forward, so the chain wiring (gap re-check with
gap+1, stale re-check with price+1, the caps) is exercised, not one call."""
import contextlib
import inspect
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

import execution
import quote_fallback
from test_stale_quote_fallback_live import STALE, UNREADABLE, _approval, _daily, _minutes, _REAL_LIVE_CHECK

ET = quote_fallback._et()


class _Clock(datetime):
    now_utc = datetime(2026, 12, 7, 14, 34, tzinfo=timezone.utc)

    @classmethod
    def now(cls, tz=None):
        return cls.now_utc if tz is None else cls.now_utc.astimezone(tz)


@pytest.fixture(autouse=True)
def _real_check(monkeypatch):
    monkeypatch.setattr(quote_fallback, "datetime", _Clock)
    monkeypatch.setattr(quote_fallback, "live_fallback_check", _REAL_LIVE_CHECK)


def _step(at_et, bars, gap_attempt, price_attempt):
    """One execute_approved run at at_et (h, m) with these Yahoo bars and
    counters. Returns (result, outcome, scheduled retry args or None, order mock)."""
    import db
    import tasks
    h, m = at_et
    _Clock.now_utc = datetime(2026, 12, 7, h, m, tzinfo=ET).astimezone(timezone.utc)
    db_fns = {n: MagicMock(return_value=None) for n, f in vars(db).items()
              if inspect.isfunction(f) and not n.startswith("_") and f.__module__ == "db"}
    with patch.multiple("db", **db_fns), \
         patch("config.STALE_QUOTE_FALLBACK_ENABLED", True), \
         patch("config.STALE_QUOTE_FALLBACK_MAX_AGE_MIN", 2), \
         patch("config.USE_BRACKET_ORDERS", False), \
         patch("ibkr.get_ib"), patch("ibkr.get_client") as client, \
         patch("ibkr.place_market_order", return_value={
             "filled_qty": 10, "fill_price": 106.0, "order_id": 1, "status": "Filled"}) as order, \
         patch("ibkr.get_latest_price", return_value=100.0), \
         patch("market_data.get_priced_quote", return_value=STALE), \
         patch("market_data.is_market_hours", return_value=True), \
         patch("market_data.check_gap_confirmation", return_value=UNREADABLE), \
         patch("quote_fallback.minute_bars", return_value=bars), \
         patch("quote_fallback.daily_bars", return_value=_daily(100.0)), \
         patch("tasks.manage_stop_place", side_effect=tasks.OrdersCallExpired("x")), \
         patch("tasks._queue_reprotect"), \
         patch("tasks.retry_deferred_entry") as retry, \
         patch("tasks.stale_quote_fallback_shadow"), \
         patch("time.sleep"), \
         patch("alerts._send"), patch("alerts.send_trade_alert"):
        client.return_value.get_open_position.side_effect = Exception("No open position")
        client.return_value.get_all_positions.return_value = []
        ok = execution.execute_approved(_approval(price_at_sizing=104.0),
                                        gap_retry_attempt=gap_attempt,
                                        price_retry_attempt=price_attempt)
        nxt = retry.apply_async.call_args.kwargs["args"] if retry.apply_async.called else None
        return ok, execution.last_outcome_reason(), nxt, order


def _gapped(n, start=(9, 30)):
    """n regular-hours bars from start of a 6% gap that holds (open 106)."""
    return _minutes(start, n, open_=106.0, close=106.0, first_open=106.0)


def test_gap_pending_then_confirmed_fills_on_the_gap_chain():
    # 09:34: five bars, gap pending -> the gap re-check, not the stale chain.
    ok, why, nxt, order = _step((9, 35), _gapped(5), 1, 1)
    assert not ok and why == "deferred: waiting for gap confirmation, re-check scheduled"
    order.assert_not_called()
    assert nxt[:2] == [77, 2] and len(nxt) == 2          # price counter restarts at 1
    # 09:40: ten bars, gap confirmed -> fills on the Yahoo price.
    ok, why, nxt, order = _step((9, 40), _gapped(10), nxt[1], 1)
    order.assert_called_once()
    assert order.call_args.args[:3] == ("NVDA", "BUY", 10)


def test_gap_never_confirms_and_the_chain_stops_at_the_cap():
    import config
    gap_attempt, seen = 1, []
    for minute in (34, 39, 44, 49):
        bars = _minutes((9, minute - 4), 5, open_=106.0, close=106.0, first_open=106.0)
        ok, why, nxt, order = _step((9, minute), bars, gap_attempt, 1)
        seen.append(why)
        order.assert_not_called()
        if nxt is None:
            break
        gap_attempt = nxt[1]
    assert seen[-1] == "skipped: opening gap unconfirmed after max checks"
    assert len(seen) == config.GAP_CONFIRMATION_MAX_RETRIES


def test_old_yahoo_bar_takes_the_stale_chain_with_price_plus_one():
    # Yahoo's last bar is 5 min old (> N = 2): rejected -> stale re-check.
    ok, why, nxt, order = _step((9, 36), _gapped(2), 1, 1)
    assert why == "deferred: stale price, re-check scheduled"
    assert nxt == [77, 1, 2]
    order.assert_not_called()
    # Next check with a fresh bar and a held gap of 10 bars -> fills.
    ok, why, nxt, order = _step((9, 40), _gapped(10), nxt[1], nxt[2])
    order.assert_called_once()


def test_gap_fading_on_yahoo_aborts_without_a_retry():
    bars = _minutes((9, 30), 10, open_=102.0, close=102.0, first_open=106.0)
    ok, why, nxt, order = _step((9, 40), bars, 1, 1)
    assert why == "skipped: opening gap fading" and nxt is None
    order.assert_not_called()
