"""Stale-sized buy vs Yahoo (record only, audit 2026-11-25-2256 / 04fe):
beside each stale_sizing_drift row, execute_approved publishes tasks.
stale_sizing_yahoo_shadow on ops from its finally, after the order call (no
Yahoo read or broker publish on the order path). The task
writes one activity row (stage stale_sizing_yahoo, join key approval_id)
with Yahoo's last 1-minute bar at or before execution's quote read and the
% gap of its close to the sizing price and to IBKR's delayed "fresh" price.
scripts/stale_sizing_readout.py joins both rows to the fill's
trade_outcomes risk per share. The order, qty, stop and timing are
unchanged. No broker, DB or network."""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

import execution
from test_stale_sizing_drift_shadow import FRESH, FRESH_ARRIVAL, FRESH_PSB, _approval, _run

NOW = datetime(2026, 11, 25, 14, 42, 58, tzinfo=timezone.utc)
SEEN = NOW.isoformat()


def _bars(last_close=106.0, last_start=NOW - timedelta(seconds=30), n=3):
    idx = pd.DatetimeIndex([last_start - timedelta(minutes=n - 1 - i) for i in range(n)])
    return pd.DataFrame({"Close": [100.0] * (n - 1) + [last_close]}, index=idx)


@pytest.fixture
def aa():
    """The task's publish; no Yahoo read may happen on the order path."""
    with patch("tasks.stale_sizing_yahoo_shadow.apply_async") as a, \
         patch("quote_fallback.minute_bars", side_effect=AssertionError("read on the order path")):
        yield a


# --- the publish (after the order) ------------------------------------------------------

def test_a_drift_row_returns_the_publish_args_and_publishes_nothing_itself(aa):
    with patch("db.log_activity_queued") as write:
        args = execution._stale_sizing_drift_shadow("NVDA", _approval(), "OPEN", 100, 100.0, 104.0,
                                                    dict(FRESH), "auto", 1, 1)
    assert write.call_args.args[0] == "stale_sizing_drift" and not aa.called
    t, aid, seen, sized, fresh, age, src, gap_n, price_n = args
    assert (t, aid, sized, fresh, age, src) == ("NVDA", 7, 100.0, 104.0, 16.2, "1min")
    assert (gap_n, price_n) == (1, 1)   # pairs this Yahoo row with this drift row
    assert datetime.fromisoformat(seen).tzinfo is not None   # the quote-read time
    import tasks
    with patch("tasks.publish_bounded", return_value="ok") as pb:
        execution._queue_stale_sizing_yahoo(args)
    assert pb.call_args.args == (tasks.stale_sizing_yahoo_shadow, args)
    assert pb.call_args.kwargs == {"queue": "ops", "expires": 600}
    execution._queue_stale_sizing_yahoo(args)   # the real bounded publish, broker stubbed
    assert aa.call_args.kwargs["retry_policy"] == {"max_retries": 0}
    assert aa.call_args.kwargs["connection"] is not None


def test_no_args_without_a_drift_row_or_when_off(aa, monkeypatch):
    import config
    with patch("db.log_activity_queued"):
        assert execution._stale_sizing_drift_shadow(
            "NVDA", _approval(FRESH_ARRIVAL, FRESH_PSB), "OPEN", 100, 100.0, 104.0, FRESH) is None
        monkeypatch.setattr(config, "STALE_SIZING_DRIFT_SHADOW_ENABLED", False)
        assert execution._stale_sizing_drift_shadow(
            "NVDA", _approval(), "OPEN", 100, 100.0, 104.0, FRESH) is None
    execution._queue_stale_sizing_yahoo(None)
    assert not aa.called


def test_a_failed_publish_is_swallowed():
    with patch("tasks.stale_sizing_yahoo_shadow.apply_async", side_effect=ConnectionError("broker")):
        assert execution._queue_stale_sizing_yahoo(["NVDA", 7, SEEN, 100.0, 104.0, 16.2, "1min"]) is None


def _ordered_run(gap_status="no_gap", publish_error=None):
    """_run with the publish watched: each publish notes whether the order
    call had already happened."""
    import ibkr
    seen = []

    def publish(*a, **k):
        seen.append(ibkr.place_market_order.called)
        if publish_error:
            raise publish_error
    with patch("tasks.stale_sizing_yahoo_shadow.apply_async", side_effect=publish) as pub:
        out = _run(_approval(), FRESH, gap_status=gap_status)
    return out, pub, seen


def test_the_publish_comes_after_the_order_call():
    (out, reason, rows, order, _), pub, seen = _ordered_run()
    assert order.called and len(rows) == 1
    assert pub.call_count == 1 and seen == [True]   # the order call came first
    assert pub.call_args.kwargs["args"][1] == 7


def test_a_raising_publish_leaves_the_order_and_outcome_unchanged():
    ok, _, _ = _ordered_run()
    bad, pub, seen = _ordered_run(publish_error=ConnectionError("broker"))
    assert pub.called and seen == [True]
    assert (ok[0], ok[1]) == (bad[0], bad[1])
    c0, c1 = ok[3].call_args, bad[3].call_args
    assert c0.args == c1.args == ("NVDA", "BUY", 100) and sorted(c0.kwargs) == sorted(c1.kwargs)


def test_a_buy_stopped_before_the_order_still_publishes_at_exit():
    (out, reason, rows, order, _), pub, seen = _ordered_run(gap_status="failed")
    assert not order.called and len(rows) == 1 and "gap" in reason.lower()
    assert pub.call_count == 1 and seen == [False]


def test_no_publish_for_a_fresh_sized_buy():
    with patch("tasks.stale_sizing_yahoo_shadow.apply_async") as pub:
        _run(_approval(FRESH_ARRIVAL, FRESH_PSB), FRESH, gap_status="no_gap")
    assert not pub.called


# --- the ops task ------------------------------------------------------------------------

_ROW_KEYS = {"approval_id", "gap_retry_attempt", "price_retry_attempt", "seen_at", "started_at", "queue_delay_s", "status", "source",
             "bar_at", "bar_age_s", "bar_in_rth", "yahoo_vs_sizing_pct", "yahoo_vs_fresh_pct",
             "fresh_age_min", "fresh_source", "elapsed_s", "error", "env"}


def _task(bars=None, side_effect=None, seen=SEEN, log_error=None):
    import tasks
    mb = MagicMock(return_value=_bars() if bars is None else bars, side_effect=side_effect)
    with patch("quote_fallback.minute_bars", mb), \
         patch("db.log_activity", side_effect=log_error) as act:
        assert tasks.stale_sizing_yahoo_shadow("NVDA", 7, seen, 100.0, 104.0, 16.2, "1min",
                                               2, 1) is None
    return act


def _row(act):
    (stage, ticker, msg, sent, extra), _ = act.call_args
    assert stage == "stale_sizing_yahoo" and ticker == "NVDA" and sent == "neutral"
    return extra, msg


def test_the_task_records_the_bar_and_both_gaps():
    r, msg = _row(_task())
    assert set(r) == _ROW_KEYS
    assert r["approval_id"] == 7 and r["seen_at"] == SEEN and r["status"] == "ok"
    assert (r["gap_retry_attempt"], r["price_retry_attempt"]) == (2, 1)
    assert r["bar_age_s"] == 30.0 and r["bar_in_rth"] is True
    assert r["yahoo_vs_sizing_pct"] == 6.0
    assert r["yahoo_vs_fresh_pct"] == round((106.0 - 104.0) / 104.0 * 100, 3)
    assert (r["fresh_age_min"], r["fresh_source"]) == (16.2, "1min")
    assert r["queue_delay_s"] is not None and r["elapsed_s"] is not None
    assert "+6.000%" in msg and "$" not in msg
    assert not {"price", "yahoo_price", "price_at_sizing", "fresh_price"} & set(r)   # no prices


def test_a_bar_after_the_quote_read_is_not_used():
    late = _bars(last_close=120.0, last_start=NOW + timedelta(minutes=2), n=1)
    r, _ = _row(_task(bars=late))
    assert r["status"] == "no_bar" and r["yahoo_vs_sizing_pct"] is None and r["bar_at"] is None


def test_a_raising_read_is_a_named_error_row():
    from celery.exceptions import SoftTimeLimitExceeded
    for exc, name in ((ConnectionError("yahoo down"), "ConnectionError"),
                      (SoftTimeLimitExceeded(), "SoftTimeLimitExceeded")):
        r, msg = _row(_task(side_effect=exc))
        assert r["status"] == "error" and r["error"] == name
        assert r["yahoo_vs_sizing_pct"] is None and set(r) == _ROW_KEYS and "n/a" in msg


def test_a_failing_row_write_is_swallowed():
    assert _task(log_error=RuntimeError("db down")).called


def test_the_task_runs_on_its_own_name_with_time_limits():
    import tasks
    t = tasks.stale_sizing_yahoo_shadow
    assert t.name == "tasks.stale_sizing_yahoo_shadow" and t.ignore_result is True
    assert (t.soft_time_limit, t.time_limit) == (20, 30)


def test_the_shared_helper_keeps_the_brief_row_shape():
    import tasks
    with patch("quote_fallback.minute_bars", return_value=_bars()):
        g = tasks._yahoo_bar_gaps("NVDA", NOW, {"brief": 100.0, "bad": None})
    assert g["status"] == "ok" and g["yahoo_vs_brief_pct"] == 6.0 and g["yahoo_vs_bad_pct"] is None
    assert set(g) == {"status", "source", "bar_at", "bar_age_s", "bar_in_rth", "error",
                      "yahoo_vs_brief_pct", "yahoo_vs_bad_pct"}


# --- the readout ---------------------------------------------------------------------------

def _readout_rows():
    from scripts import stale_sizing_readout as ro
    drift = [{"ts": NOW, "ticker": "NVDA", "extra_json": {
                 "approval_id": 7, "action": "OPEN", "reasons": ["stale", "daily_fallback"],
                 "drift_pct": 4.0, "fresh_age_min": 16.2, "fresh_source": "1min",
                 "stop_anchored": False, "risk_per_share_change_pct": 40.0}},
             {"ts": NOW, "ticker": "AMD", "extra_json": {"approval_id": 8, "action": "ADD",
                                                         "reasons": ["unknown"], "drift_pct": -1.0}}]
    yahoo = [{"ts": NOW, "ticker": "NVDA", "extra_json": {
        "approval_id": 7, "status": "ok", "bar_age_s": 30.0, "bar_in_rth": True,
        "yahoo_vs_sizing_pct": 6.0, "yahoo_vs_fresh_pct": 1.923}}]
    outs = [{"approval_id": 7, "planned_risk_per_share": 10.0, "fill_risk_per_share": 13.5}]
    return ro, ro.build_rows(drift, yahoo, outs)


def test_the_readout_joins_by_approval_id():
    _, rows = _readout_rows()
    a, b = rows
    assert (a["yahoo_status"], a["yahoo_vs_sizing_pct"], a["filled"]) == ("ok", 6.0, True)
    assert a["fill_rps_vs_planned_pct"] == 35.0 and a["est_rps_change_pct"] == 40.0
    assert a["fill_minus_est_pct"] == -5.0
    assert (b["yahoo_status"], b["yahoo_rows"], b["filled"], b["fill_rps_vs_planned_pct"]) == \
        (None, 0, False, None)


def test_the_readout_prints_percentages_only():
    ro, rows = _readout_rows()
    text = ro.render(rows, "live")
    assert "2 stale_sizing_drift rows; 1 with a fill row" in text
    assert "'no row': 1" in text and "'ok': 1" in text
    assert "+35.00%" in text and "$" not in text
    assert "13.5" not in text and "10.0" not in text   # no risk-per-share dollars


def test_the_readout_refuses_another_port(monkeypatch, capsys):
    from scripts import stale_sizing_readout as ro
    monkeypatch.setenv("SUPABASE_PORT", "5432")
    assert ro.main([]) == 2
    assert "6543" in capsys.readouterr().err


def test_the_readout_fetch_is_read_only():
    import inspect
    from scripts import stale_sizing_readout as ro
    src = inspect.getsource(ro)
    for word in ("INSERT", "UPDATE ", "DELETE", "commit("):
        assert word not in src
    cur = MagicMock()
    cur.description = [("ts",), ("ticker",), ("extra_json",)]
    cur.fetchall.return_value = []
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    assert ro.fetch(conn, "live") == ([], [], [])
    assert cur.execute.call_args_list[0].args[0] == "SET TRANSACTION READ ONLY"
    conn.rollback.assert_called_once()


def test_execution_and_tasks_are_not_brief_modules():
    from agents import analyst
    assert "execution" not in analyst._BRIEF_MODULES and "tasks" not in analyst._BRIEF_MODULES


def test_the_task_still_takes_the_seven_arg_form():
    """A message queued before the attempts were added still runs."""
    import tasks
    with patch("quote_fallback.minute_bars", return_value=_bars()), patch("db.log_activity") as act:
        tasks.stale_sizing_yahoo_shadow("NVDA", 7, SEEN, 100.0, 104.0, 16.2, "1min")
    r, _ = _row(act)
    assert r["status"] == "ok" and r["gap_retry_attempt"] is None


def test_the_readout_pairs_each_attempt_and_puts_the_fill_on_the_last():
    from scripts import stale_sizing_readout as ro

    def drift(gap, drift_pct):
        return {"ts": NOW, "ticker": "NVDA", "extra_json": {
            "approval_id": 7, "gap_retry_attempt": gap, "price_retry_attempt": 1, "action": "OPEN",
            "reasons": ["stale"], "drift_pct": drift_pct, "risk_per_share_change_pct": 40.0}}

    def yahoo(gap, pct):
        return {"ts": NOW, "ticker": "NVDA", "extra_json": {
            "approval_id": 7, "gap_retry_attempt": gap, "price_retry_attempt": 1, "status": "ok",
            "yahoo_vs_sizing_pct": pct}}
    rows = ro.build_rows([drift(1, 4.0), drift(2, 5.0)], [yahoo(2, 7.5), yahoo(1, 6.0)],
                         [{"approval_id": 7, "planned_risk_per_share": 10.0, "fill_risk_per_share": 13.5}])
    a, b = rows
    assert (a["gap_retry_attempt"], a["yahoo_vs_sizing_pct"], a["yahoo_rows"]) == (1, 6.0, 1)
    assert (b["gap_retry_attempt"], b["yahoo_vs_sizing_pct"], b["yahoo_rows"]) == (2, 7.5, 1)
    assert (a["filled"], a["fill_on_later_row"], a["fill_rps_vs_planned_pct"]) == (False, True, None)
    assert (b["filled"], b["fill_on_later_row"], b["fill_rps_vs_planned_pct"]) == (True, False, 35.0)
    text = ro.render(rows, "live")
    assert "1 with a fill row" in text and "| 1/1 |" in text and "later row" in text


# --- the success path (test_entry_ref_age._execute: fill, stop, alert, entry_ref row) ---------

_ARGS9 = ["NVDA", 171, SEEN, 100.0, 104.0, 16.2, "1min", 1, 1]


def _filled(shadow_returns=_ARGS9, queue=None):
    """A filled OPEN through execute_approved, with the drift shadow
    returning shadow_returns and _queue_stale_sizing_yahoo replaced by
    `queue` (the real one, broker publish stubbed, when None)."""
    from test_entry_ref_age import _execute
    extra = [patch("execution._stale_sizing_drift_shadow", return_value=shadow_returns)]
    if queue is not None:
        extra.append(patch("execution._queue_stale_sizing_yahoo", side_effect=queue))
    return _execute(extra_patches=extra)


def test_a_raising_queue_helper_leaves_the_filled_buy_unchanged():
    ok, rows, order, placed = _filled()
    calls = []

    def boom(args):
        calls.append(args)
        raise RuntimeError("queue helper broke")
    ok2, rows2, order2, placed2 = _filled(queue=boom)
    assert ok is True and ok2 is True and calls == [_ARGS9]
    assert placed.call_args.args == placed2.call_args.args == ("NVDA", "BUY", 1)
    assert sorted(placed.call_args.kwargs) == sorted(placed2.call_args.kwargs)
    assert order == order2 and order.index("stop") < order.index("alert") < order.index("entry_ref_age")
    assert len(rows) == len(rows2) == 1


@pytest.mark.parametrize("garbage", ["abc", 5, {"x": 1}, [None]])
def test_garbage_from_the_shadow_still_fills(garbage):
    ok, rows, order, placed = _filled(shadow_returns=garbage)
    assert ok is True and placed.call_args.args == ("NVDA", "BUY", 1)
    assert "stop" in order and "alert" in order and len(rows) == 1


def test_at_publish_time_the_order_stop_and_alert_are_done():
    import alerts
    import ibkr
    import tasks
    seen = []

    def publish(task, args, **kw):
        seen.append((ibkr.place_market_order.called, tasks.manage_stop_place.called,
                     alerts.send_trade_alert.called, task.name, list(args)))
        return "ok"
    with patch("tasks.publish_bounded", side_effect=publish):
        ok, _, _, _ = _filled()
    assert ok is True
    assert seen == [(True, True, True, "tasks.stale_sizing_yahoo_shadow", _ARGS9)]
