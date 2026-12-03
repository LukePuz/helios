"""Stale-sizing drift shadow (record only): a BUY whose sizing price came
from a stale, daily-bar-fallback or unknown-source quote and that passed the
drift guard gets one queued activity row (stage stale_sizing_drift) with the
sources, the fresh quote's age, the drift, and at the fresh price the %
change in risk per share and in the qty the same risk budget would buy. The
quote is the one execution already read; the order, qty, stop and timing
are unchanged; every exception is swallowed. No broker, DB or network."""
import copy
from unittest.mock import patch

import pytest

import execution

FRESH = {"price": 104.0, "is_stale": False, "age_minutes": 16.2, "market_open": True,
         "price_source": "1min"}
# The shapes crew writes: risk_json.arrival (_arrival_record) and
# risk_json.price_source_buy (_price_source_buy_fresh, whose fresh_* keys are
# the sizing quote's).
STALE_ARRIVAL = {"sizing_price_source": "latest_quote", "sizing_price_is_stale": True}
STALE_PSB = {"fresh_at": "sizing", "fresh_source": "latest_quote",
             "fresh_quote_source": "daily_fallback", "fresh_is_stale": True}
FRESH_ARRIVAL = {"sizing_price_source": "latest_quote", "sizing_price_is_stale": False}
FRESH_PSB = {"fresh_at": "sizing", "fresh_source": "latest_quote",
             "fresh_quote_source": "1min", "fresh_is_stale": False}


def _approval(arrival=STALE_ARRIVAL, psb=STALE_PSB, action="OPEN", price_at_sizing=100.0,
              stop=90.0, qty=100, dollars=10000.0):
    rj = {"shares_initial": qty, "price_at_sizing": price_at_sizing, "stop_loss_price": stop,
          "dollar_amount": dollars}
    if arrival is not None:
        rj["arrival"] = dict(arrival)
    if psb is not None:
        rj["price_source_buy"] = dict(psb)
    return {"id": 7, "ticker": "NVDA", "action": action, "conviction": 7,
            "thesis_bucket": "Accelerator", "stop_loss_price": stop, "risk_json": rj}


def _rec(approval=None, fresh=104.0, qty=100, sized=100.0, **kw):
    return execution._stale_sizing_drift_record(approval or _approval(), "OPEN", qty, sized,
                                                fresh, FRESH, **kw)


# --- the record -------------------------------------------------------------------

def test_stale_daily_fallback_sizing_is_recorded():
    rec = _rec(trigger="auto_retry", gap_retry_attempt=2, price_retry_attempt=3)
    assert rec["reasons"] == ["stale", "daily_fallback"]
    assert (rec["sizing_price_source"], rec["sizing_price_quote_source"], rec["fresh_source"],
            rec["fresh_age_min"], rec["fresh_is_stale"]) == ("latest_quote", "daily_fallback",
                                                             "1min", 16.2, False)
    assert (rec["trigger"], rec["gap_retry_attempt"], rec["price_retry_attempt"]) == ("auto_retry", 2, 3)
    assert rec["drift_pct"] == 4.0
    # risk per share 10 -> 14: +40%; the same budget (1000) buys 71 at 14;
    # the dollar amount (10000) buys 96 at 104, so the smaller is 71
    assert rec["risk_per_share_change_pct"] == rec["risk_per_share_change_pct_raw"] == 40.0
    assert rec["budget_qty_vs_actual_pct"] == -29.0
    assert rec["capped_qty_vs_actual_pct"] == -29.0
    assert rec["stop_known"] is True and rec["stop_below_fresh"] is True
    assert rec["stop_anchored"] is False
    assert rec["approval_id"] == 7 and rec["mode"] == "shadow"


def test_the_bar_source_is_read_from_price_source_buy_then_arrival():
    only_arrival = _approval(arrival={**STALE_ARRIVAL, "sizing_price_quote_source": "daily_fallback"},
                             psb=None)
    assert _rec(only_arrival)["sizing_price_quote_source"] == "daily_fallback"
    both = _approval(arrival={**STALE_ARRIVAL, "sizing_price_quote_source": "1min"})
    assert _rec(both)["sizing_price_quote_source"] == "daily_fallback"
    # a daily-bar sizing quote not flagged stale still gets a row
    rec = _rec(_approval(arrival=FRESH_ARRIVAL, psb={**FRESH_PSB, "fresh_quote_source": "daily_fallback"}))
    assert rec["reasons"] == ["daily_fallback"]


def test_a_lower_fresh_price_uses_the_anchored_stop():
    """stop 95, sized 100, fresh 95.5: the approval's stop sits within 1% of
    a fill there, so execution would place it at 95.5 x 95/100."""
    rec = _rec(_approval(stop=95.0), fresh=95.5)
    assert rec["stop_anchored"] is True
    assert rec["risk_per_share_change_pct_raw"] == -90.0
    assert rec["budget_qty_vs_actual_pct_raw"] == 900.0
    # anchored round(90.725, 2): risk per share 5 -> 4.78 (-4.4%); 500 / 4.78 = 104 shares
    assert rec["risk_per_share_change_pct"] == -4.4
    assert rec["budget_qty_vs_actual_pct"] == 4.0
    # 10000 / 95.5 = 104 shares, so the cap does not bind
    assert rec["capped_qty_vs_actual_pct"] == 4.0


def test_a_fresh_price_under_the_stop_has_only_anchored_fields():
    rec = _rec(_approval(stop=95.0), fresh=94.0)
    assert rec["stop_below_fresh"] is False and rec["stop_anchored"] is True
    assert rec["risk_per_share_change_pct_raw"] is None and rec["budget_qty_vs_actual_pct_raw"] is None
    # anchored 89.3: risk per share 5 -> 4.7
    assert rec["risk_per_share_change_pct"] == -6.0


def test_the_dollar_cap_binds_on_a_higher_fresh_price():
    # stop 70: planned 30, at 104 it is 34; budget 3000 / 34 = 88; 9000 / 104 = 86
    rec = _rec(_approval(stop=70.0, dollars=9000.0))
    assert rec["budget_qty_vs_actual_pct"] == -12.0 and rec["capped_qty_vs_actual_pct"] == -14.0
    assert _rec(_approval(stop=70.0, dollars=None))["capped_qty_vs_actual_pct"] is None


def test_unknown_sizing_source_is_recorded():
    for arrival in (None, {}, {"sizing_price_source": None}):
        rec = _rec(_approval(arrival, psb=None), fresh=101.0)
        assert rec["reasons"] == ["unknown"] and rec["sizing_price_source"] is None


def test_fresh_sizing_gives_no_record():
    assert _rec(_approval(FRESH_ARRIVAL, FRESH_PSB)) is None
    assert _rec(_approval({"sizing_price_source": "session_quote", "sizing_price_is_stale": None},
                          psb=None)) is None


def test_no_stop_leaves_the_qty_fields_empty():
    rec = _rec(_approval(stop=None))
    assert rec["stop_known"] is False and rec["stop_anchored"] is None
    assert rec["risk_per_share_change_pct"] is None and rec["budget_qty_vs_actual_pct_raw"] is None


def test_missing_prices_give_no_record():
    for sized, fresh in ((None, 104.0), (100.0, None), (0, 104.0), (float("nan"), 104.0)):
        assert _rec(sized=sized, fresh=fresh) is None


def test_record_has_no_prices_or_share_counts():
    rec = _rec()
    assert not {"price", "price_at_sizing", "fresh_price", "stop", "shares", "qty",
                "would_be_qty", "dollar_amount"} & set(rec)


# --- the writer ---------------------------------------------------------------------

def test_shadow_queues_one_row_and_leaves_the_approval_unchanged():
    ap = _approval()
    before = copy.deepcopy(ap)
    with patch("db.log_activity_queued") as write:
        execution._stale_sizing_drift_shadow("NVDA", ap, "OPEN", 100, 100.0, 104.0, dict(FRESH),
                                             "auto", 1, 1)
    assert ap == before
    (stage, ticker, msg, sent, rec), _ = write.call_args
    assert (stage, ticker, sent) == ("stale_sizing_drift", "NVDA", "neutral")
    assert "stale/daily_fallback" in msg and "$" not in msg and rec["env"]
    assert rec["trigger"] == "auto"


def test_shadow_writes_nothing_for_fresh_sizing_or_when_off(monkeypatch):
    import config
    with patch("db.log_activity_queued") as write:
        execution._stale_sizing_drift_shadow("NVDA", _approval(FRESH_ARRIVAL, FRESH_PSB), "OPEN",
                                             100, 100.0, 104.0, FRESH)
        monkeypatch.setattr(config, "STALE_SIZING_DRIFT_SHADOW_ENABLED", False)
        execution._stale_sizing_drift_shadow("NVDA", _approval(), "OPEN", 100, 100.0, 104.0, FRESH)
    write.assert_not_called()


@pytest.mark.parametrize("where", ["record", "queue"])
def test_a_raising_recorder_is_swallowed_and_warned(where, caplog):
    import logging
    target = ("execution._stale_sizing_drift_record" if where == "record"
              else "db.log_activity_queued")
    caplog.set_level(logging.WARNING, logger=execution.log.name)
    with patch(target, side_effect=RuntimeError("boom")):
        assert execution._stale_sizing_drift_shadow(
            "NVDA", _approval(), "OPEN", 100, 100.0, 104.0, FRESH) is None
    assert any("stale sizing drift record not written: RuntimeError" in r.getMessage()
               and r.levelno == logging.WARNING for r in caplog.records)


# --- inside execute_approved --------------------------------------------------------

class _Sent(Exception):
    """Stops execute_approved at the order call, after its args are seen."""


def _run(approval, quote, gap_status="failed", shadow="on", monkeypatch=None):
    """execute_approved with the pre-order quote given. gap "failed" aborts
    the buy at the opening-gap check; "no_gap" goes on through the cash
    re-check (mocked) to ibkr.place_market_order, which records its args and
    raises so nothing after it runs. shadow: "on", "raise" (the shadow
    itself raises) or "off". Returns (outcome, reason, rows, order mock)."""
    import config
    gap = {"status": gap_status, "gap_pct": 0.06, "retracement_pct": 0.6, "open_price": 106.0,
           "prior_close": 100.0, "current_price": 103.6}
    extra = []
    if shadow == "raise":
        extra.append(patch("execution._stale_sizing_drift_shadow",
                           side_effect=RuntimeError("shadow raised")))
    if shadow == "off":
        extra.append(patch.object(config, "STALE_SIZING_DRIFT_SHADOW_ENABLED", False))
    with patch("ibkr.get_ib"), patch("ibkr.get_client"), \
         patch("risk_manager.RiskManager") as rm, \
         patch("ibkr.place_market_order", side_effect=_Sent("order")) as order, \
         patch("ibkr.place_bracket_order", side_effect=_Sent("bracket")), \
         patch("market_data.get_priced_quote", return_value=dict(quote)) as pq, \
         patch("market_data.is_market_hours", return_value=True), \
         patch("market_data.check_gap_confirmation", return_value=gap), \
         patch("execution._buy_room_at_execution", side_effect=lambda t, a, sh, *x, **k: (sh, None)), \
         patch("tasks.retry_deferred_entry"), patch("time.sleep"), patch("alerts._send"), \
         patch("tasks.stale_quote_fallback_shadow"), \
         patch("db.log_activity_queued") as write:
        for p in extra:
            p.start()
        try:
            rm.return_value.is_halted.return_value = False
            out = execution.execute_approved(approval, trigger="auto")
            reason = execution.last_outcome_reason()
        finally:
            for p in reversed(extra):
                p.stop()
    rows = [c for c in write.call_args_list if c.args and c.args[0] == "stale_sizing_drift"]
    return out, reason, rows, order, pq


def test_execute_approved_records_a_stale_sized_buy_that_passed_the_drift_guard():
    out, reason, rows, order, pq = _run(_approval(), FRESH)
    assert len(rows) == 1 and rows[0].args[4]["drift_pct"] == 4.0
    assert rows[0].args[4]["trigger"] == "auto" and rows[0].args[4]["gap_retry_attempt"] == 1
    assert pq.call_count == 1   # the quote already read: no extra read
    assert reason and "gap" in reason.lower()
    order.assert_not_called()


def test_execute_approved_writes_no_row_for_a_fresh_sized_buy():
    _, _, rows, _, _ = _run(_approval(FRESH_ARRIVAL, FRESH_PSB), FRESH)
    assert rows == []


def test_execute_approved_writes_no_row_when_the_drift_guard_aborts():
    _, reason, rows, order, _ = _run(_approval(), {**FRESH, "price": 120.0})
    assert rows == [] and not order.called and "drift" in reason


def test_the_gap_abort_outcome_is_the_same_with_the_shadow_on_raising_or_off():
    runs = [_run(_approval(), FRESH, shadow=m) for m in ("on", "raise", "off")]
    assert len({(r[0], r[1]) for r in runs}) == 1
    assert [len(r[2]) for r in runs] == [1, 0, 0]


def test_the_order_is_the_same_with_the_shadow_on_raising_or_off():
    runs = [_run(_approval(), FRESH, gap_status="no_gap", shadow=m) for m in ("on", "raise", "off")]
    calls = [r[3].call_args for r in runs]
    assert all(c is not None for c in calls), [r[1] for r in runs]
    # on_submitted is a new closure each run: compare its name, not identity
    shape = [(c.args, sorted(c.kwargs), getattr(c.kwargs.get("on_submitted"), "__qualname__", None))
             for c in calls]
    assert shape[0] == shape[1] == shape[2]
    assert calls[0].args == ("NVDA", "BUY", 100)
    assert len({(r[0], r[1]) for r in runs}) == 1
    assert [len(r[2]) for r in runs] == [1, 0, 0]


def test_execution_is_not_a_brief_module():
    from agents import analyst
    assert "execution" not in analyst._BRIEF_MODULES
