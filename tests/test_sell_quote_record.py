"""TRIM/EXIT record the pre-submit quote they went out on (limitations audit
2026-12-05 23:23 #3): one sell_quote_at_submit activity row, queued from
execute_approved's finally. Record only."""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import execution

SUB = datetime(2026, 12, 7, 14, 35, tzinfo=timezone.utc)
BAR = datetime(2026, 12, 4, 21, 0, tzinfo=timezone.utc)


def _pq(stale=True, source="daily_fallback"):
    return {"price": 100.0, "bar_time": "x", "bar_time_utc": BAR, "age_minutes": 4295.0,
            "is_stale": stale, "market_open": True, "price_source": source}


def test_row_records_a_stale_daily_fallback_quote():
    with patch("db.log_activity_queued") as q:
        assert execution._record_sell_quote("NVDA", {"id": 5}, "EXIT", _pq(), SUB) is True
    stage, ticker, msg, sentiment, x = q.call_args.args
    assert (stage, ticker, sentiment) == ("sell_quote_at_submit", "NVDA", "neutral")
    assert "stale daily_fallback quote" in msg
    assert x["quote_stale_at_sell"] is True and x["no_quote"] is False
    assert x["price_source"] == "daily_fallback" and x["age_minutes"] == 4295.0
    assert x["bar_time_utc"] == BAR.isoformat() and x["submitted_at"] == SUB.isoformat()
    assert x["approval_id"] == 5 and x["action"] == "EXIT" and x["quote_price"] == 100.0


def test_no_quote_and_fresh_quote():
    with patch("db.log_activity_queued") as q:
        execution._record_sell_quote("NVDA", {"id": 5}, "TRIM", None, SUB)
    x = q.call_args.args[4]
    assert x["no_quote"] is True and x["quote_stale_at_sell"] is None
    assert "no quote" in q.call_args.args[2]
    with patch("db.log_activity_queued") as q:
        execution._record_sell_quote("NVDA", {"id": 5}, "TRIM", _pq(False, "1min"), SUB)
    assert q.call_args.args[4]["quote_stale_at_sell"] is False


def test_never_raises():
    with patch("db.log_activity_queued", side_effect=RuntimeError("db down")):
        assert execution._record_sell_quote("NVDA", {"id": 5}, "EXIT", _pq(), SUB) is False
    with patch("db.log_activity_queued"):
        assert execution._record_sell_quote("NVDA", None, "EXIT", _pq(), SUB) is False


def test_not_sent_is_labelled():
    with patch("db.log_activity_queued") as q:
        execution._record_sell_quote("NVDA", {"id": 5}, "EXIT", _pq(), SUB, False)
    assert q.call_args.args[4]["submit_attempted"] is False
    assert "not sent" in q.call_args.args[2]


# End to end through execute_approved (from the 872c9e5b review's probe).
def _run(action="EXIT", pq_kw=None, place_kw=None, extra=()):
    import inspect
    from contextlib import ExitStack
    import db
    from test_entry_ref_age import QUOTE, _pq as entry_pq
    approval = {"id": 171, "ticker": "NVDA", "action": action, "conviction": 7,
                "risk_json": {"shares_initial": 1, "price_at_sizing": 100.0}}
    order = []
    db_fns = {n: MagicMock(return_value=None) for n, f in vars(db).items()
              if inspect.isfunction(f) and not n.startswith("_") and f.__module__ == "db"}
    db_fns["log_activity_queued"] = MagicMock(side_effect=lambda *a, **k: order.append(a[0]))
    pos = MagicMock()
    pos.qty = 1
    pq_kw = pq_kw or {"return_value": entry_pq()}
    place_kw = place_kw or {"return_value": {"filled_qty": 1, "fill_price": 100.0, "order_id": 1,
                                             "perm_id": 77, "status": "Filled",
                                             "quote": dict(QUOTE)}}
    with patch.multiple("db", **db_fns), \
         patch("ibkr.get_ib"), patch("ibkr.get_client") as client, \
         patch("ibkr.place_market_order", **place_kw) as placed, \
         patch("ibkr.get_latest_price", return_value=100.0), \
         patch("market_data.get_priced_quote", **pq_kw), \
         patch("market_data.is_market_hours", return_value=True), \
         patch("execution._stops_still_resting", return_value={}), \
         patch("execution._pushed_shares_held", return_value=None), \
         patch("execution._restore_stop_after_failed_sell"), \
         patch("execution._now_utc", return_value=SUB), \
         patch("stop_lock.assert_held"), \
         patch("alerts._send"), \
         patch("alerts.send_trade_alert", side_effect=lambda **k: order.append("alert")), \
         ExitStack() as st:
        for p in extra:
            st.enter_context(p)
        client.return_value.get_open_position.return_value = pos
        client.return_value.get_all_positions.return_value = [pos]
        ok = execution.execute_approved(approval)
    rows = [c.args for c in db_fns["log_activity_queued"].call_args_list
            if c.args[0] == "sell_quote_at_submit"]
    return ok, rows, order, placed


def test_exit_and_trim_write_one_row_after_the_alert():
    for action in ("EXIT", "TRIM"):
        ok, rows, order, placed = _run(action)
        assert placed.called and len(rows) == 1
        x = rows[0][4]
        assert x["action"] == action and x["submit_attempted"] is True
        assert x["quote_stale_at_sell"] is False and x["price_source"] == "1min"
        if "alert" in order:
            assert order.index("sell_quote_at_submit") > order.index("alert")


def test_quote_error_still_sells_and_records_no_quote():
    ok, rows, _, placed = _run(pq_kw={"side_effect": RuntimeError("quote down")})
    assert placed.called and len(rows) == 1 and rows[0][4]["no_quote"] is True


def test_place_raise_records_attempted():
    ok, rows, _, placed = _run(place_kw={"side_effect": RuntimeError("socket")})
    assert placed.called and len(rows) == 1 and rows[0][4]["submit_attempted"] is True


def test_order_args_unchanged_when_the_record_raises():
    _, _, _, base = _run()
    with patch("execution._record_sell_quote", side_effect=RuntimeError("boom")):
        ok, _, _, raised = _run()
    assert raised.call_args.args == base.call_args.args


def test_execute_approved_rows_name_their_path():
    with patch("db.log_activity_queued") as q:
        execution._record_sell_quote("NVDA", {"id": 5}, "EXIT", _pq(), SUB, True)
    assert q.call_args.args[4]["path"] == "execute_approved"


def test_mechanical_sale_row_from_the_order_quote():
    res = {"order_id": 9, "status": "Filled", "filled_qty": 2,
           "quote": {"bid": 99.9, "ask": 100.1, "last": 100.0, "quote_time": "t",
                     "quote_age_s": 1.5, "md_type_label": "live"}}
    with patch("db.log_activity_queued") as q:
        assert execution._record_mech_sell_quote("NVDA", "backstop", res) is True
    stage, ticker, msg, _, x = q.call_args.args
    assert stage == "sell_quote_at_submit" and "1.5s old" in msg
    assert x["path"] == "backstop" and x["quote_age_s"] == 1.5 and x["md_type_label"] == "live"
    assert x["filled"] is True and x["no_quote"] is False and x["quote_stale_at_sell"] is None
    with patch("db.log_activity_queued") as q:
        execution._record_mech_sell_quote("NVDA", "profit_target", {"filled_qty": 0})
    x = q.call_args.args[4]
    assert x["no_quote"] is True and x["filled"] is False and "age unknown" in q.call_args.args[2]
    with patch("db.log_activity_queued", side_effect=RuntimeError("db")):
        assert execution._record_mech_sell_quote("NVDA", "backstop", None) is False


def test_mechanical_sales_call_the_record_after_the_order():
    import inspect
    import risk_manager
    import tasks
    src = inspect.getsource(risk_manager.RiskManager._partial_sell_and_resize_stop)
    assert src.index('_record_mech_sell_quote(ticker, "profit_target"') > \
        src.index('ibkr.place_market_order(ticker, "SELL", sell_qty)')
    src = inspect.getsource(tasks._execute_backstop_sell)
    assert src.index('_record_mech_sell_quote(ticker, "backstop"') > \
        src.index('ibkr.place_market_order(ticker, "SELL", owned)')
