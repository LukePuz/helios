"""near_stop on position_exit_frame rows (audit 2026-11-26-2253 #3), record
only: the price's distance above its stop in percent of the price and in
ATRs, with the ATR, its source and window. Monitor rows are unchanged. No
threshold, flag, route, review, alert, prompt or task. No broker, DB or LLM."""
import inspect
import math
import threading
from unittest.mock import MagicMock, patch

import pytest

import config
import tasks

REC_KEYS = {"price", "price_basis", "stop_price", "stop_drop_pct", "stop_dist_atr", "atr",
            "atr_source", "atr_window_bars", "atr_window_last", "atr_read"}


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setattr(config, "NEAR_STOP_RECORD_ENABLED", True)


def _bars(n, start_close=100.0, rng=2.0, day0=1):
    """n daily rows, oldest first: close steps +1, high/low = close +/- rng/2,
    so every true range is max(rng, |h - prev c|, |l - prev c|)."""
    out = []
    for i in range(n):
        c = start_close + i
        out.append({"date": f"2026-10-{day0 + i:02d}", "open": c, "high": c + rng / 2,
                    "low": c - rng / 2, "close": c, "volume": 1})
    return out


def _ref_atr(rows):
    from risk_manager import _compute_atr
    return _compute_atr([{"h": b["high"], "l": b["low"], "c": b["close"]} for b in rows])


# --- the ATR -----------------------------------------------------------------

def test_the_atr_is_the_stops_true_range_mean_over_the_newest_19_rows():
    bars = _bars(30)
    atr, n, last, read = tasks._near_stop_atr(bars)
    assert read == "ok" and n == 18 and last == "2026-10-30"
    assert atr == pytest.approx(_ref_atr(bars[-19:]))


def test_the_window_is_get_atrs_price_history_read():
    """_cached_bars_for_atr reads get_atr's default days + 5 rows: 19."""
    from risk_manager import RiskManager, _cached_bars_for_atr
    assert inspect.signature(RiskManager.get_atr).parameters["days"].default == 14
    assert tasks.NEAR_STOP_ATR_ROWS == 19
    seen = {}

    def fake(ticker, days=260, strict=False):
        seen["days"] = days
        return _bars(30)[-days:]
    with patch("db.get_price_history", fake):
        rows = _cached_bars_for_atr("NVDA", days=14)
    from risk_manager import _compute_atr
    assert seen["days"] == 19
    assert tasks._near_stop_atr(_bars(30))[0] == pytest.approx(_compute_atr(rows))


@pytest.mark.parametrize("bars, read, n", [
    ([], "no_bars", 0), (None, "no_bars", 0), (_bars(1), "too_few_bars", 0)])
def test_too_little_history(bars, read, n):
    atr, got_n, _last, got = tasks._near_stop_atr(bars)
    assert atr is None and got == read and got_n == n


def test_a_nan_bar_is_nonfinite_and_a_flat_window_is_zero():
    bars = _bars(5)
    bars[2]["high"] = float("nan")
    assert tasks._near_stop_atr(bars)[3] == "nonfinite"
    flat = [{"date": f"2026-10-0{i + 1}", "high": 10.0, "low": 10.0, "close": 10.0} for i in range(5)]
    assert tasks._near_stop_atr(flat)[3] == "zero"


@pytest.mark.parametrize("i", [0, 9, 17, 18])
def test_a_nan_close_anywhere_in_the_window_is_nonfinite(i):
    """_compute_atr's max() passes over a NaN previous close (max(2.0, nan,
    nan) is 2.0), so the window is checked before it is called."""
    bars = _bars(30)
    window = bars[-19:]
    window[i]["close"] = float("nan")
    from risk_manager import _compute_atr
    hlc = [{"h": b["high"], "l": b["low"], "c": b["close"]} for b in window]
    if i < 18:                                   # a NaN previous close: hidden by max()
        assert math.isfinite(_compute_atr(hlc))
    atr, n, _last, read = tasks._near_stop_atr(bars)
    assert atr is None and read == "nonfinite" and n == 18


def test_an_infinite_low_is_nonfinite():
    bars = _bars(30)
    bars[-3]["low"] = float("-inf")
    assert tasks._near_stop_atr(bars)[3] == "nonfinite"


def test_a_nan_bar_before_the_window_is_ignored():
    bars = _bars(30)
    bars[0]["close"] = float("nan")
    assert tasks._near_stop_atr(bars)[3] == "ok"


def test_a_bad_bar_is_an_error_class_not_a_raise():
    atr, n, last, read = tasks._near_stop_atr([{"date": "2026-10-01"}, {"date": "2026-10-02"}])
    assert atr is None and read == "error:KeyError"


# --- the record --------------------------------------------------------------

def test_distance_in_percent_and_atrs():
    with patch("tasks._near_stop_atr", return_value=(2.0, 18, "2026-11-25", "ok")):
        out = tasks._near_stop_record(100.0, 95.0, [], "frame_close")
    assert out == {"near_stop_error": None, "near_stop": {
        "price": 100.0, "price_basis": "frame_close", "stop_price": 95.0,
        "stop_drop_pct": 5.0, "stop_dist_atr": 2.5, "atr": 2.0, "atr_source": "price_history",
        "atr_window_bars": 18, "atr_window_last": "2026-11-25", "atr_read": "ok"}}


def test_the_audits_anet_ratios():
    """Audit 2026-11-26-2253 #3: ANET 6.56% above its stop (above_stop_pct,
    price / stop - 1) with ATR 9.0% of the close. In percent of the price
    the drop is 6.16%, so the distance is 0.68 ATR; 6.56 / 9.0 = 0.73 divides
    a percent of the stop by a percent of the price."""
    close = 100.0
    stop = close / 1.0656
    with patch("tasks._near_stop_atr", return_value=(9.0, 18, "2026-11-26", "ok")):
        r = tasks._near_stop_record(close, stop, [], "frame_close")["near_stop"]
    assert r["stop_drop_pct"] == 6.16 and r["stop_dist_atr"] == 0.68
    assert round((close / stop - 1) * 100, 2) == 6.56          # the audit's above_stop_pct


def test_stop_drop_pct_is_not_above_stop_pct():
    """Percent of the price, not of the stop: 105 over a stop of 100."""
    with patch("tasks._near_stop_atr", return_value=(2.0, 18, "2026-11-25", "ok")):
        r = tasks._near_stop_record(105.0, 100.0, [], "frame_close")["near_stop"]
    assert r["stop_drop_pct"] == 4.76
    assert tasks._exit_frame({"entry_price": 100.0, "stop_price": 100.0},
                             [{"date": "2026-11-25", "close": 105.0}])["above_stop_pct"] == 5.0


def test_below_the_stop_is_negative():
    with patch("tasks._near_stop_atr", return_value=(2.0, 18, "2026-11-25", "ok")):
        r = tasks._near_stop_record(90.0, 95.0, [], "frame_close")["near_stop"]
    assert r["stop_drop_pct"] == -5.56 and r["stop_dist_atr"] == -2.5


@pytest.mark.parametrize("price, stop", [(None, 95.0), (100.0, None), (100.0, 0), (0, 95.0),
                                         ("x", 95.0), (float("nan"), 95.0), (100.0, -1.0)])
def test_a_missing_input_gives_none_distances(price, stop):
    with patch("tasks._near_stop_atr", return_value=(2.0, 18, "2026-11-25", "ok")):
        r = tasks._near_stop_record(price, stop, [], "frame_close")["near_stop"]
    assert set(r) == REC_KEYS
    assert r["stop_drop_pct"] is None and r["stop_dist_atr"] is None
    assert r["atr"] == 2.0                       # the ATR is still recorded


def test_no_atr_keeps_the_percent():
    with patch("tasks._near_stop_atr", return_value=(None, 0, None, "too_few_bars")):
        r = tasks._near_stop_record(100.0, 95.0, [], "frame_close")["near_stop"]
    assert r["stop_drop_pct"] == 5.0 and r["stop_dist_atr"] is None and r["atr"] is None
    assert r["atr_read"] == "too_few_bars"


def test_a_failure_is_none_plus_the_error_class():
    with patch("tasks._near_stop_atr", side_effect=RuntimeError("boom")):
        assert tasks._near_stop_record(100.0, 95.0, [], "frame_close") == \
            {"near_stop": None, "near_stop_error": "RuntimeError"}


def test_off_gives_no_key(monkeypatch):
    monkeypatch.setattr(config, "NEAR_STOP_RECORD_ENABLED", False)
    assert tasks._near_stop_record(100.0, 95.0, _bars(30), "frame_close") == {}


def _code_only(fn):
    """fn's source without docstrings (ast.unparse), so prose can't match."""
    import ast
    import textwrap
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    for node in ast.walk(tree):
        body = getattr(node, "body", None)
        if isinstance(body, list) and body and isinstance(body[0], ast.Expr) \
                and isinstance(getattr(body[0], "value", None), ast.Constant) \
                and isinstance(body[0].value.value, str):
            body.pop(0)
    return ast.unparse(tree)


def test_no_threshold_flag_or_side_effect_in_the_code():
    fns = (tasks._near_stop_atr, tasks._near_stop_record)
    src = "\n".join(_code_only(f) for f in fns)
    for n in ("apply_async", ".delay(", "send_task", "alerts", "near\":", "\"near\"",
              "is_near", "review", "route", "config.NEAR_STOP_", "get_price_history",
              "db."):
        assert n not in src, n
    # No comparison reads the distance: the computed diff, stop_drop_pct and
    # stop_dist_atr are only stored.
    import ast
    for node in ast.walk(ast.parse(src)):
        if isinstance(node, ast.Compare) and not all(
                isinstance(op, (ast.Is, ast.IsNot)) for op in node.ops):   # a None check only
            text = ast.unparse(node)
            assert "diff" not in text and "stop_d" not in text, text
    assert set(tasks._near_stop_record(100.0, 95.0, _bars(30), "x")["near_stop"]) == REC_KEYS


# --- position_exit_frame -----------------------------------------------------

_STOP = {"ticker": "ANET", "entry_price": 100.0, "stop_price": 127.0,
         "thesis_bucket": "Compounder", "trailing_active": True,
         "profit_target_taken": False, "opened_at": "2026-10-01 14:00:00"}


def _frame_row(bars):
    client = MagicMock()
    client.get_all_positions.return_value = [MagicMock(symbol="ANET", qty=1)]
    with patch("tasks.book_gap_risk_record", return_value=False), \
         patch("tasks.book_deployment_record", return_value=False), \
         patch("tasks._add_open_risk_to_stop"), \
         patch("db.get_all_position_stops", return_value=[dict(_STOP)]), \
         patch("db.get_price_history", return_value=bars) as gp, \
         patch("tasks._get_client", return_value=client), \
         patch("db.get_active_plan", return_value=None), \
         patch("db.get_next_earnings", return_value=None), \
         patch("db.log_activity_direct") as act:
        tasks.position_exit_frame()
    assert act.call_count == 1 and act.call_args.args[0] == "position_exit_frame"
    return act.call_args.args[4], gp.call_count


def test_the_frame_row_carries_near_stop_from_its_own_bars():
    bars = _bars(40, start_close=100.0)                   # last close 139
    row, reads = _frame_row(bars)
    ns = row["near_stop"]
    assert row["near_stop_error"] is None and reads == 1  # no extra read
    assert ns["price"] == 139.0 and ns["price_basis"] == "frame_close" and ns["stop_price"] == 127.0
    atr = _ref_atr(bars[-19:])
    assert ns["atr"] == round(atr, 4) and ns["stop_dist_atr"] == round(12.0 / atr, 2)
    assert ns["stop_drop_pct"] == round(12.0 / 139.0 * 100, 2)
    assert ns["atr_window_bars"] == 18 and ns["atr_source"] == "price_history"


def test_the_other_frame_fields_are_unchanged(monkeypatch):
    bars = _bars(40)
    on, _ = _frame_row(bars)
    monkeypatch.setattr(config, "NEAR_STOP_RECORD_ENABLED", False)
    off, _ = _frame_row(bars)
    assert "near_stop" not in off
    assert {k: v for k, v in on.items() if k not in ("near_stop", "near_stop_error")} == off


def test_a_failed_record_still_writes_the_frame_row():
    with patch("tasks._near_stop_atr", side_effect=RuntimeError("x")):
        row, _ = _frame_row(_bars(40))
    assert row["near_stop"] is None and row["near_stop_error"] == "RuntimeError"
    assert row["above_stop_pct"] is not None


# --- monitor_action: unchanged ------------------------------------------------

def _join():
    for t in threading.enumerate():
        if t.name == "monitor-action":
            t.join(5)


_RES = [{"ticker": "ANET", "action": "STOP_TRIGGERED", "current_price": 128.0,
         "stop_price": 127.0, "rth": True}]


def test_monitor_rows_carry_no_near_stop_and_read_no_bars():
    """Lead decision after review: row 21 is frame-only. The monitor writer
    sits beside the backstop sell and must not take a pool connection."""
    with patch("market_data.minutes_since_open", return_value=1.2), \
         patch("market_data.market_session", return_value="rth"), \
         patch("db.get_price_history") as gp, \
         patch("catalyst_service.client.upcoming_events", return_value=[]), \
         patch("db.log_activity_direct") as act:
        tasks._record_monitor_actions("check_trailing_stops", _RES)
        _join()
    gp.assert_not_called()
    extra = act.call_args.args[4]
    assert "near_stop" not in extra and "near_stop_error" not in extra
    # macro_print_window reads the catalyst calendar (local SQLite, not the
    # Postgres pool), on the writer thread (audit 2026-12-06 07:23 #2).
    assert set(extra) == {"task", "action", "minutes_since_open", "market_session",
                          "current_price", "stop_price", "rth", "pct_vs_stop",
                          "macro_print_window", "env"}


def test_the_monitor_code_has_no_near_stop():
    for fn in (tasks._record_monitor_actions, tasks._monitor_price_fields):
        assert "near_stop" not in inspect.getsource(fn)
    assert not hasattr(tasks, "_monitor_near_stop")


def test_no_task_is_published():
    from celery.app.task import Task
    with patch.object(Task, "apply_async") as aa, patch.object(tasks.app, "send_task") as st:
        _frame_row(_bars(40))
    aa.assert_not_called()
    st.assert_not_called()


# --- config, registry and the fixed hashes -----------------------------------

def test_the_switch_is_shipped_on_and_not_read_from_env():
    import pathlib
    src = pathlib.Path(config.__file__).read_text()
    assert "\nNEAR_STOP_RECORD_ENABLED = True\n" in src
    assert 'getenv("NEAR_STOP_RECORD_ENABLED"' not in src
    from agents import analyst
    assert "NEAR_STOP_RECORD_ENABLED" not in analyst._config_env_record().get("env_set", ())


def test_the_registry_stage():
    import importlib.util
    import pathlib
    p = pathlib.Path(tasks.__file__).resolve().parent / "scripts" / "shadow_registry_check.py"
    spec = importlib.util.spec_from_file_location("src_near_stop", p)
    src = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(src)
    st = {s["stage"]: s for s in src.STAGES}["near_stop"]
    assert st["switch"] == "NEAR_STOP_RECORD_ENABLED" and st["expect_rows"] == "conditional"
    assert st["trigger"] == src._stage("position_exit_frame")
    assert st["sources"] == ((src._ACT, "stage = 'position_exit_frame' AND "
                                        "jsonb_typeof(extra_json->'near_stop') = 'object'"),)


def test_template_shas_unchanged():
    from agents import analyst
    assert analyst._template_shas() == {
        "prompt_template_sha": "20741dbf0d97", "brief_template_sha": "2d7efec589d0",
        "prompt_template_full_sha": "9ff2d21497b2", "brief_template_full_sha": "a994de527dcd",
        "prompt_db_queries_sha": "1ce9c6ccff32", "addon_template_sha": "ea7b89255103"}


def test_the_record_is_finite_or_none():
    for price, stop in ((100.0, 95.0), (1e-9, 1e-12)):
        r = tasks._near_stop_record(price, stop, _bars(30), "frame_close")["near_stop"]
        for k in ("stop_drop_pct", "stop_dist_atr", "atr"):
            assert r[k] is None or math.isfinite(r[k])
