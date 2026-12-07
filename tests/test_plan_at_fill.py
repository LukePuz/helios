"""Plan at fill (record only, config PLAN_AT_FILL_RECORD_ENABLED): one
activity row, stage plan_at_fill, per OPEN/ADD market BUY with a confirmed
fill price, comparing the verdict's plan levels (from the approval's own
analyst_json, no read) with the fill in percent. Queued from
execute_approved's finally; the order, the stop and the return value are
unchanged."""
import inspect
from contextlib import ExitStack
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

import config
import db
import execution

SUB = datetime(2026, 11, 20, 15, 0, 30, tzinfo=timezone.utc)
PQ = {"price": 107.0, "is_stale": False, "age_minutes": 1.0, "market_open": True,
      "price_source": "yahoo_1m", "bar_time": None, "bar_time_utc": None}


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setattr(config, "PLAN_AT_FILL_RECORD_ENABLED", True)


def _analyst(relation="NEW_PLAN", price=100.0, target="$115", downside="$93", plan=True):
    aj = {"action": "OPEN", "valuation": {"bull_case_target": target,
                                          "downside_scenario": downside},
          "expected_downside_pct": None, "provenance": {}}
    if plan:
        aj["provenance"]["plan"] = {"relation": relation, "plan_id": 41, "price": price}
    return aj


# ── arithmetic ───────────────────────────────────────────────────────────────

def test_example_arithmetic():
    m = execution._plan_at_fill_math(100, 115, 93, 107)
    assert m["entry_to_fill_pct"] == 7.0
    assert m["target_dist_pct_at_entry"] == 15.0
    assert m["target_dist_pct_at_fill"] == pytest.approx(7.48, abs=0.005)
    assert m["invalidation_dist_pct_at_entry"] == 7.0
    assert m["invalidation_dist_pct_at_fill"] == pytest.approx(13.08, abs=0.005)
    assert m["rr_at_entry"] == pytest.approx(2.143, abs=0.0005)
    assert m["rr_at_fill"] == pytest.approx(0.571, abs=0.0005)


def test_missing_and_bad_levels_give_none():
    m = execution._plan_at_fill_math(100, None, 93, 107)
    assert m["target_dist_pct_at_entry"] is None and m["rr_at_entry"] is None
    assert m["invalidation_dist_pct_at_fill"] == pytest.approx(13.08, abs=0.005)
    m = execution._plan_at_fill_math(100, 115, None, 107)
    assert m["rr_at_fill"] is None and m["target_dist_pct_at_fill"] is not None
    m = execution._plan_at_fill_math(None, 115, 93, 107)
    assert m["entry_to_fill_pct"] is None and m["rr_at_entry"] is None
    assert m["rr_at_fill"] == pytest.approx(0.571, abs=0.0005)
    for bad in (float("nan"), float("inf"), "x", 0, -5):
        m = execution._plan_at_fill_math(100, 115, 93, bad)
        assert m["entry_to_fill_pct"] is None and m["rr_at_fill"] is None
        assert m["rr_at_entry"] is not None
    # A fill at or below the invalidation: no positive risk, so no R:R.
    m = execution._plan_at_fill_math(100, 115, 93, 92)
    assert m["invalidation_dist_pct_at_fill"] < 0 and m["rr_at_fill"] is None


# ── the record helper ────────────────────────────────────────────────────────

def _ref(fill=107.0, order_type="MARKET", qty=1):
    return {"order_type": order_type, "submit_price_source": "yahoo_1m",
            "sizing_price_source": "daily_fallback", "sizing_price_is_stale": True,
            "order_result": {"fill_price": fill, "filled_qty": qty}}


def _record(aj, ref=None, action="OPEN", writer=None):
    approval = {"id": 171, "analyst_json": aj, "risk_json": {"shares_initial": 1}}
    w = writer or MagicMock()
    with patch("db.log_activity_queued", w):
        ok = execution._record_plan_at_fill("NVDA", approval, action,
                                            _ref() if ref is None else ref)
    return ok, w


def test_row_from_a_new_plan():
    ok, w = _record(_analyst())
    assert ok is True and w.call_count == 1
    stage, ticker, msg, sentiment, x = w.call_args.args
    assert (stage, ticker, sentiment) == ("plan_at_fill", "NVDA", "neutral")
    assert x["plan"] == "stored" and x["plan_relation"] == "NEW_PLAN" and x["plan_id"] == 41
    assert x["approval_id"] == 171 and x["action"] == "OPEN"
    assert x["entry_to_fill_pct"] == 7.0 and x["rr_at_fill"] == pytest.approx(0.571, abs=0.0005)
    assert x["fill_price_source"] == "yahoo_1m" and x["sizing_price_source"] == "daily_fallback"
    assert x["partial"] is False and x["has_target"] is True and x["has_invalidation"] is True
    assert "2.143" in msg and "0.571" in msg


def test_follow_is_labelled_verdict_and_revise_uses_the_new_plan_id():
    _, w = _record(_analyst(relation="FOLLOW"))
    assert w.call_args.args[4]["plan"] == "verdict"
    aj = _analyst(relation="REVISE")
    aj["provenance"]["plan"]["new_plan_id"] = 42
    _, w = _record(aj)
    x = w.call_args.args[4]
    assert x["plan"] == "stored" and x["plan_id"] == 42


def test_failed_plan_insert_is_not_labelled_stored():
    aj = _analyst(relation="REVISE")          # REVISE with no new_plan_id: insert failed
    _, w = _record(aj)
    x = w.call_args.args[4]
    assert x["plan"] == "verdict" and x["plan_id"] is None
    aj = _analyst(relation="NEW_PLAN")
    aj["provenance"]["plan"]["plan_id"] = None
    _, w = _record(aj)
    assert w.call_args.args[4]["plan"] == "verdict"


def test_invalidation_source_dollar_or_pct_fallback():
    _, w = _record(_analyst())
    assert w.call_args.args[4]["invalidation_source"] == "dollar"
    aj = _analyst(downside="a recession")
    aj["expected_downside_pct"] = -7.0
    _, w = _record(aj)
    x = w.call_args.args[4]
    assert x["invalidation_source"] == "pct_fallback" and x["has_invalidation"] is True
    _, w = _record(_analyst(downside="no figure"))
    assert w.call_args.args[4]["invalidation_source"] is None


def test_fill_above_target_gives_non_positive_rr():
    m = execution._plan_at_fill_math(100.0, 115.0, 93.0, 116.0)
    assert m["rr_at_fill"] is not None and m["rr_at_fill"] <= 0


def test_no_values_are_prices_or_counts():
    _, w = _record(_analyst())
    x = w.call_args.args[4]
    for k in x:
        assert "price" not in k or k.endswith("_source") or k.endswith("_is_stale"), k
    assert not {"fill_price", "entry_price", "target_price", "invalidation_price", "qty",
                "shares"} & set(x)


def test_no_plan_writes_a_none_row():
    ok, w = _record(_analyst(plan=False))
    assert ok is True
    x = w.call_args.args[4]
    assert x["plan"] == "none" and x["plan_id"] is None and x["plan_relation"] is None
    assert all(x[k] is None for k in execution._PLAN_AT_FILL_KEYS)
    assert x["has_target"] is None
    ok, w = _record({})   # no analyst_json at all
    assert ok is True and w.call_args.args[4]["plan"] == "none"
    ok, w = _record(_analyst(price=None))   # observation without a verdict price
    assert w.call_args.args[4]["plan"] == "none"


def test_missing_levels():
    _, w = _record(_analyst(target="none given", downside=None))
    x = w.call_args.args[4]
    assert x["plan"] == "stored" and x["has_target"] is False and x["has_invalidation"] is False
    assert x["entry_to_fill_pct"] == 7.0
    assert x["target_dist_pct_at_fill"] is None and x["rr_at_entry"] is None


def test_never_raises_when_the_writer_raises():
    ok, _ = _record(_analyst(), writer=MagicMock(side_effect=RuntimeError("db down")))
    assert ok is False
    with patch("execution._plan_at_fill_math", side_effect=RuntimeError("boom")), \
         patch("db.log_activity_queued") as w:
        assert execution._record_plan_at_fill("NVDA", {"analyst_json": _analyst()}, "OPEN",
                                              _ref()) is False
    assert w.call_count == 0
    assert execution._record_plan_at_fill("NVDA", None, "OPEN", _ref()) is False


def test_not_written_for_sells_unfilled_or_brackets():
    for action in ("TRIM", "EXIT"):
        ok, w = _record(_analyst(), action=action)
        assert ok is False and w.call_count == 0
    for ref in (_ref(fill=None, qty=0), _ref(order_type="BRACKET"), {}, None):
        approval = {"id": 1, "analyst_json": _analyst()}
        with patch("db.log_activity_queued") as w:
            assert execution._record_plan_at_fill("NVDA", approval, "OPEN", ref) is False
        assert w.call_count == 0


def test_switch_off_writes_nothing(monkeypatch):
    monkeypatch.setattr(config, "PLAN_AT_FILL_RECORD_ENABLED", False)
    ok, w = _record(_analyst())
    assert ok is False and w.call_count == 0


def test_helper_makes_no_read():
    """The only call on db is the queued writer; no broker, quote or plan read."""
    import ast
    import textwrap
    tree = ast.parse(textwrap.dedent(inspect.getsource(execution._record_plan_at_fill)))
    attrs = {(c.func.value.id, c.func.attr) for c in ast.walk(tree)
             if isinstance(c, ast.Call) and isinstance(c.func, ast.Attribute)
             and isinstance(c.func.value, ast.Name)}
    assert {a for a in attrs if a[0] == "db"} == {("db", "log_activity_queued")}
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    assert not names & {"ibkr", "market_data", "tasks", "requests", "get_active_plan"}


# ── execute_approved ─────────────────────────────────────────────────────────

def _execute(action="OPEN", place=None, aj=None, extra_patches=(), trigger=None):
    approval = {"id": 171, "ticker": "NVDA", "action": action, "conviction": 7,
                "thesis_bucket": "Accelerator", "stop_loss_price": 90.0,
                "analyst_json": _analyst() if aj is None else aj,
                "risk_json": {"shares_initial": 1, "price_at_sizing": 107.0,
                              "stop_loss_price": 90.0}}
    order = []
    db_fns = {n: MagicMock(return_value=None) for n, f in vars(db).items()
              if inspect.isfunction(f) and not n.startswith("_") and f.__module__ == "db"}
    db_fns["log_activity_queued"] = MagicMock(side_effect=lambda *a, **k: order.append(a[0]))
    place = place or {"return_value": {"filled_qty": 1, "fill_price": 107.0, "order_id": 1,
                                       "perm_id": 77, "status": "Filled"}}
    with patch.multiple("db", **db_fns), \
         patch("ibkr.get_ib"), patch("ibkr.get_client") as client, \
         patch("ibkr.place_market_order", **place) as placed, \
         patch("ibkr.get_latest_price", return_value=107.0), \
         patch("market_data.get_priced_quote", return_value=dict(PQ, price_source="1min")), \
         patch("market_data.check_gap_confirmation", return_value={"status": "no_gap"}), \
         patch("market_data.is_market_hours", return_value=True), \
         patch("execution._whole_position_stop", return_value=(95.0, None)), \
         patch("execution._now_utc", return_value=SUB), \
         patch("tasks.manage_stop_place",
               side_effect=lambda *a, **k: order.append("stop") or {"order_id": 9}), \
         patch("alerts._send"), \
         patch("alerts.send_trade_alert", side_effect=lambda **k: order.append("alert")):
        client.return_value.get_open_position.side_effect = Exception("No open position")
        client.return_value.get_all_positions.return_value = []
        with ExitStack() as st:
            for p in extra_patches:
                st.enter_context(p)
            ok = (execution.execute_approved(approval) if trigger is None
                  else execution.execute_approved(approval, trigger=trigger))
    rows = [c.args for c in db_fns["log_activity_queued"].call_args_list
            if c.args[0] == "plan_at_fill"]
    return ok, rows, order, placed, db_fns


def test_filled_open_writes_one_row_last():
    ok, rows, order, placed, _ = _execute()
    assert ok is True and len(rows) == 1
    assert order.index("plan_at_fill") > order.index("stop")
    assert order.index("plan_at_fill") > order.index("alert")
    x = rows[0][4]
    assert x["entry_to_fill_pct"] == 7.0 and x["fill_price_source"] == "1min"
    assert x["rr_at_fill"] == pytest.approx(0.571, abs=0.0005)
    assert placed.call_args.args == ("NVDA", "BUY", 1)


def test_order_and_return_unchanged_when_the_record_raises(monkeypatch):
    ok_on, _, _, placed_on, _ = _execute()
    with patch("execution._record_plan_at_fill", side_effect=RuntimeError("boom")):
        ok_raise, _, _, placed_raise, _ = _execute()
    monkeypatch.setattr(config, "PLAN_AT_FILL_RECORD_ENABLED", False)
    ok_off, rows_off, _, placed_off, _ = _execute()
    assert ok_on is ok_raise is ok_off is True and rows_off == []
    assert placed_on.call_args.args == placed_raise.call_args.args == placed_off.call_args.args


def test_writer_raising_keeps_the_return_value():
    def boom(*a, **k):
        if a[0] == "plan_at_fill":
            raise RuntimeError("queue gone")
    ok, _, _, _, _ = _execute(extra_patches=(patch("db.log_activity_queued", side_effect=boom),))
    assert ok is True


def test_unfilled_buy_writes_no_row():
    place = {"return_value": {"filled_qty": 0, "fill_price": None, "order_id": 1,
                              "perm_id": 77, "status": "Submitted"}}
    _, rows, _, _, _ = _execute(place=place)
    assert rows == []


def test_row_carries_the_trigger_and_the_approval_age():
    from datetime import datetime, timedelta, timezone
    approval = {"id": 171, "analyst_json": _analyst(), "risk_json": {"shares_initial": 1},
                "timestamp": datetime.now(timezone.utc) - timedelta(hours=15)}
    w = MagicMock()
    with patch("db.log_activity_queued", w):
        assert execution._record_plan_at_fill("NVDA", approval, "OPEN", _ref(), "auto_retry")
    x = w.call_args.args[4]
    assert x["trigger"] == "auto_retry"
    assert x["approval_age_min"] == pytest.approx(900, abs=1)
    # Older callers and approvals without a timestamp: None, still recorded.
    _, w2 = _record(_analyst())
    assert w2.call_args.args[4]["trigger"] is None
    assert w2.call_args.args[4]["approval_age_min"] is None


def test_age_helper_never_raises():
    from datetime import datetime, timezone
    assert execution._plan_at_fill_age_min({}) is None
    assert execution._plan_at_fill_age_min({"timestamp": "2026-12-07"}) is None
    naive = datetime(2026, 12, 7, 14, 0)
    assert execution._plan_at_fill_age_min(
        {"timestamp": naive}, now=datetime(2026, 12, 7, 14, 30, tzinfo=timezone.utc)) == 30.0


def test_execute_approved_passes_its_trigger():
    _, rows, _, _, _ = _execute(trigger="auto_retry")
    assert len(rows) == 1 and rows[0][4]["trigger"] == "auto_retry"
    _, rows, _, _, _ = _execute()
    assert rows[0][4]["trigger"] == "telegram"   # execute_approved's default
    import json
    json.dumps({k: rows[0][4][k] for k in ("trigger", "approval_age_min")})


def test_pre_submit_invalidation_distance_from_the_submit_price():
    ref = dict(_ref(), submit_price=100.0)
    ok, w = _record(_analyst(), ref=ref)
    x = w.call_args.args[4]
    inv = x["invalidation_dist_pct_at_fill"]
    assert x["pre_submit_invalidation_dist_pct"] is not None
    # Same invalidation level, measured from 100 instead of the 107 fill.
    assert x["pre_submit_invalidation_dist_pct"] < inv
    _, w2 = _record(_analyst())          # no submit price in the ref
    assert w2.call_args.args[4]["pre_submit_invalidation_dist_pct"] is None


def test_entry_ref_carries_the_submit_price_but_its_row_keys_are_unchanged():
    from datetime import datetime, timezone
    rec = execution._entry_ref_at_submit({}, {"price": 101.5, "price_source": "1min"},
                                         datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc))
    assert rec["submit_price"] == 101.5
    w = MagicMock()
    with patch("db.log_activity_queued", w):
        execution._record_entry_ref_age("NVDA", {"id": 1}, "OPEN", rec)
    assert "submit_price" not in w.call_args.args[4]
