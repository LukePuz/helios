"""Record-only open risk to the stop on position_exit_frame rows (audit
2026-11-25-2056 #1, roadmap 04fc): per row (close - stop) x qty / NAV, with
book_heat's floor at 0, and the book total; fractions only."""
import json
from unittest.mock import patch

import pytest

import config
import tasks


@pytest.fixture(autouse=True)
def _no_book_rows():
    with patch("tasks.book_gap_risk_record", return_value=False), \
         patch("tasks.book_deployment_record", return_value=False):
        yield


def _stop(ticker, stop_price):
    return {"ticker": ticker, "entry_price": 100.0, "stop_price": stop_price,
            "thesis_bucket": "Compounder", "trailing_active": False,
            "profit_target_taken": False, "opened_at": "2026-10-01 14:00:00"}


def _client(held=()):
    class _P:
        def __init__(self, s):
            self.symbol, self.qty = s, 1

    class _C:
        def get_all_positions(self):
            return [_P(s) for s in held]
    return _C()


def _snap(positions, pv=10000.0, age=3.0):
    return {"positions": positions, "pv": pv, "age_min": age, "stops": []}


def _bars_for(close_by_ticker):
    return lambda t, days=400: ([] if close_by_ticker.get(t) is None else
                                [{"date": "2026-11-24", "close": 1.0},
                                 {"date": "2026-11-25", "close": close_by_ticker[t]}])


def _run(stops, closes, snap=None, snap_raises=None):
    inp = patch("agents.crew._book_heat_inputs",
                side_effect=snap_raises) if snap_raises else \
        patch("agents.crew._book_heat_inputs", return_value=snap)
    with patch("db.get_all_position_stops", return_value=stops), \
         patch("db.get_price_history", side_effect=_bars_for(closes)), \
         patch("tasks._get_client", return_value=_client([s["ticker"] for s in stops if isinstance(s, dict)])), \
         inp, patch("db.log_activity_direct") as act:
        tasks.position_exit_frame()
    return {c.args[1]: c.args[4] for c in act.call_args_list}


def test_the_switch_ships_on():
    assert config.OPEN_RISK_TO_STOP_RECORD_ENABLED is True


def test_per_row_frac_and_book_total():
    rows = _run([_stop("NVDA", 92.0), _stop("AMD", 45.0)], {"NVDA": 110.0, "AMD": 50.0},
                _snap({"NVDA": {"qty": 10, "market_value": 1100.0},
                       "AMD": {"qty": 20, "market_value": 1000.0}}))
    assert rows["NVDA"]["open_risk_to_stop_frac"] == round(18.0 * 10 / 10000, 6)   # 0.018
    assert rows["AMD"]["open_risk_to_stop_frac"] == round(5.0 * 20 / 10000, 6)     # 0.01
    o = rows["NVDA"]["open_risk_to_stop"]
    assert o == {"read": "ok", "stop_source": "position_stops",
                 "price_source": "price_history_close", "stop_at_or_above_price": False}
    book = rows["AMD"]["open_risk_book"]
    assert book == rows["NVDA"]["open_risk_book"]
    assert book["book_open_risk_to_stop_frac"] == 0.028
    assert book["n_rows"] == 2 and book["n_by_read"] == {"ok": 2}
    assert book["n_held_without_stop_row"] == 0 and book["snapshot_read"] == "ok"


def test_uses_the_frame_close_not_the_snapshot_price():
    # snapshot market_value implies 200/share; the frame's close is 110
    rows = _run([_stop("NVDA", 92.0)], {"NVDA": 110.0},
                _snap({"NVDA": {"qty": 10, "market_value": 2000.0}}))
    assert rows["NVDA"]["open_risk_to_stop_frac"] == 0.018


def test_a_missing_stop_is_none_and_counted():
    rows = _run([_stop("NVDA", None), _stop("AMD", 45.0)], {"NVDA": 110.0, "AMD": 50.0},
                _snap({"NVDA": {"qty": 10}, "AMD": {"qty": 20}}))
    assert rows["NVDA"]["open_risk_to_stop_frac"] is None
    assert rows["NVDA"]["open_risk_to_stop"]["read"] == "no_stop"
    book = rows["NVDA"]["open_risk_book"]
    assert book["book_open_risk_to_stop_frac"] == 0.01
    assert book["n_by_read"] == {"no_stop": 1, "ok": 1}


def test_a_stop_above_the_price_counts_zero_and_is_flagged():
    rows = _run([_stop("NVDA", 120.0)], {"NVDA": 110.0}, _snap({"NVDA": {"qty": 10}}))
    assert rows["NVDA"]["open_risk_to_stop_frac"] == 0.0
    assert rows["NVDA"]["open_risk_to_stop"]["stop_at_or_above_price"] is True
    assert rows["NVDA"]["open_risk_book"]["n_stop_at_or_above_price"] == 1
    assert rows["NVDA"]["open_risk_book"]["book_open_risk_to_stop_frac"] == 0.0


def test_a_zero_nav_gives_none_and_the_book_counts_it():
    rows = _run([_stop("NVDA", 92.0)], {"NVDA": 110.0}, _snap({"NVDA": {"qty": 10}}, pv=0.0))
    assert rows["NVDA"]["open_risk_to_stop_frac"] is None
    assert rows["NVDA"]["open_risk_to_stop"]["read"] == "no_portfolio_value"
    assert rows["NVDA"]["open_risk_book"]["book_open_risk_to_stop_frac"] is None
    assert rows["NVDA"]["open_risk_book"]["n_by_read"] == {"no_portfolio_value": 1}


def test_a_stop_row_the_snapshot_does_not_hold_and_a_held_name_without_one():
    rows = _run([_stop("NVDA", 92.0)], {"NVDA": 110.0},
                _snap({"MSFT": {"qty": 5}, "FLAT": {"qty": 0}}))
    assert rows["NVDA"]["open_risk_to_stop"]["read"] == "not_in_snapshot"
    assert rows["NVDA"]["open_risk_book"]["n_held_without_stop_row"] == 1    # MSFT, not FLAT


def test_no_price_snapshot_errors_and_stale_snapshot():
    rows = _run([_stop("NVDA", 92.0)], {"NVDA": None}, _snap({"NVDA": {"qty": 10}}))
    assert rows["NVDA"]["open_risk_to_stop"]["read"] == "no_price"
    rows = _run([_stop("NVDA", 92.0)], {"NVDA": 110.0}, snap=None)
    assert rows["NVDA"]["open_risk_to_stop"]["read"] == "no_snapshot"
    assert rows["NVDA"]["open_risk_book"]["book_open_risk_to_stop_frac"] is None
    rows = _run([_stop("NVDA", 92.0)], {"NVDA": 110.0}, snap_raises=RuntimeError("db"))
    assert rows["NVDA"]["open_risk_to_stop"]["read"] == "error: RuntimeError"
    rows = _run([_stop("NVDA", 92.0)], {"NVDA": 110.0}, _snap({"NVDA": {"qty": 10}}, age=40.0))
    assert rows["NVDA"]["open_risk_book"]["snapshot_read"] == "stale_snapshot"
    assert rows["NVDA"]["open_risk_to_stop_frac"] == 0.018                  # still computed


def test_no_price_qty_or_nav_in_the_row():
    rows = _run([_stop("NVDA", 92.0)], {"NVDA": 110.0},
                _snap({"NVDA": {"qty": 10, "market_value": 1100.0}}, pv=12345.0))
    added = {k: rows["NVDA"][k] for k in ("open_risk_to_stop_frac", "open_risk_to_stop", "open_risk_book")}
    text = json.dumps(added)
    for v in ("12345", "1100", "110.0", "92.0", '"qty"'):
        assert v not in text, v


def test_off_leaves_the_frame_rows_as_before():
    stops, closes = [_stop("NVDA", 92.0)], {"NVDA": 110.0}
    with patch.object(config, "OPEN_RISK_TO_STOP_RECORD_ENABLED", False):
        off = _run(stops, closes, _snap({"NVDA": {"qty": 10}}))
    on = _run(stops, closes, _snap({"NVDA": {"qty": 10}}))
    new = {"open_risk_to_stop_frac", "open_risk_to_stop", "open_risk_book",
           "open_risk_gap_adjusted", "uncapped_weight_frac"}
    assert not new & set(off["NVDA"])
    assert {k: v for k, v in on["NVDA"].items() if k not in new} == off["NVDA"]


def test_a_failure_inside_the_record_never_raises_and_writes_every_row():
    with patch("tasks._open_risk_to_stop", side_effect=RuntimeError("x")):
        rows = _run([_stop("NVDA", 92.0), _stop("AMD", 45.0)], {"NVDA": 110.0, "AMD": 50.0},
                    _snap({"NVDA": {"qty": 10}, "AMD": {"qty": 20}}))
    assert set(rows) == {"NVDA", "AMD"}
    assert rows["AMD"]["open_risk_book"] == {"read": "error: RuntimeError"}
    assert "gain_pct" in rows["AMD"]


def test_pure_helper_edges():
    f = tasks._open_risk_to_stop
    assert f(92.0, 110.0, {"qty": 10}, 10000.0) == (0.018, "ok", False)
    assert f(110.0, 110.0, {"qty": 10}, 10000.0) == (0.0, "ok", True)          # at the price
    assert f(92.0, 110.0, {"qty": -3}, 10000.0)[1] == "not_in_snapshot"        # a short
    assert f(float("nan"), 110.0, {"qty": 10}, 10000.0)[1] == "no_stop"
    assert f(92.0, 110.0, None, 10000.0)[1] == "not_in_snapshot"
    assert f(92.0, 110.0, {"qty": 10}, None)[1] == "no_portfolio_value"
    assert tasks._frame_last_close([{"date": "2026-11-25", "close": 3.0},
                                    {"date": "2026-11-24", "close": 2.0},
                                    {"date": "2026-11-26", "close": float("nan")}]) == 3.0
    assert tasks._frame_last_close([]) is None


def test_one_stop_row_that_fails_to_build_is_skipped_and_the_rest_are_written():
    real = tasks._exit_frame

    def flaky(stop, bars):
        if stop.get("ticker") == "BAD":
            raise RuntimeError("frame")
        return real(stop, bars)
    with patch("tasks._exit_frame", side_effect=flaky):
        rows = _run([_stop("NVDA", 92.0), None, _stop("BAD", 1.0), _stop("AMD", 45.0)],
                    {"NVDA": 110.0, "AMD": 50.0, "BAD": 5.0},
                    _snap({"NVDA": {"qty": 10}, "AMD": {"qty": 20}, "BAD": {"qty": 1}}))
    assert set(rows) == {"NVDA", "AMD"}
    assert rows["AMD"]["open_risk_book"]["n_rows"] == 2
    assert rows["AMD"]["open_risk_book"]["book_open_risk_to_stop_frac"] == 0.028


# ---------------------------------------------------- audit 2256 #5 additions

def _gap_bars(close, gaps_pct, n_pad=0):
    """Daily bars oldest first whose overnight gaps (open / prior close - 1)
    are gaps_pct, ending at close; every intraday move returns to the open."""
    bars, c = [], 100.0
    for i in range(n_pad):
        bars.append({"date": f"2025-01-{i + 1:02d}", "open": c, "close": c})
    seq = [{"date": "2026-01-01", "open": c, "close": c}]
    for k, g in enumerate(gaps_pct):
        o = seq[-1]["close"] * (1 + g / 100.0)
        seq.append({"date": f"2026-{1 + (k + 1) // 28:02d}-{1 + (k + 1) % 28:02d}", "open": o, "close": o})
    scale = close / seq[-1]["close"]
    return bars + [{"date": b["date"], "open": b["open"] * scale, "close": b["close"] * scale}
                   for b in seq]


def _run_bars(stops, bars_by_ticker, snap):
    with patch("db.get_all_position_stops", return_value=stops), \
         patch("db.get_price_history", side_effect=lambda t, days=400: bars_by_ticker.get(t, [])), \
         patch("tasks._get_client", return_value=_client([s["ticker"] for s in stops])), \
         patch("agents.crew._book_heat_inputs", return_value=snap), \
         patch("db.log_activity_direct") as act:
        tasks.position_exit_frame()
    return {c.args[1]: c.args[4] for c in act.call_args_list}


def test_gap_tail_matches_book_gap_risk_on_the_same_bars():
    bars = _gap_bars(110.0, [-12.0, 1.0, -3.0, 2.0, 0.5] * 20)
    tail = tasks._name_gap_tail("NVDA", bars)
    ref = tasks._book_gap_risk({"NVDA": {"qty": 10, "market_value": 1100.0}}, 10000.0,
                               {"NVDA": 92.0}, {"NVDA": bars})["positions"][0]
    assert tail["read"] == "ok"
    assert (tail["gap_p5_pct"], tail["gap_p1_pct"], tail["n_gaps"]) == \
           (ref["gap_p5_pct"], ref["gap_p1_pct"], ref["n_gaps"])
    assert tasks._name_gap_tail("NVDA", [])["read"] == "no_gaps"
    assert tasks._name_gap_tail("NVDA", None)["read"] == "no_gaps"


def test_gap_adjusted_helper():
    f = tasks._gap_adjusted_open_risk
    # stop 8.2% below the close; a -12% gap fills below it, a -3% gap does not
    assert f(101.0, 110.0, {"qty": 10}, 10000.0, -12.0) == round(0.12 * 110.0 * 10 / 10000, 6)
    assert f(101.0, 110.0, {"qty": 10}, 10000.0, -3.0) == round(9.0 * 10 / 10000, 6)
    assert f(101.0, 110.0, {"qty": 10}, 10000.0, 2.0) == round(9.0 * 10 / 10000, 6)   # an up tail
    assert f(120.0, 110.0, {"qty": 10}, 10000.0, 1.0) == 0.0                         # stop above
    assert f(101.0, 110.0, {"qty": 10}, 10000.0, None) is None
    assert f(101.0, 110.0, {"qty": 10}, 0.0, -5.0) is None
    assert f(101.0, 110.0, None, 10000.0, -5.0) is None
    assert f(float("nan"), 110.0, {"qty": 10}, 10000.0, -5.0) is None


def test_gap_adjusted_rows_and_book():
    gaps = [-12.0, 1.0, -3.0, 2.0, 0.5] * 20
    bars = {"NVDA": _gap_bars(110.0, gaps), "AMD": _gap_bars(50.0, [0.2, -0.1] * 50)}
    rows = _run_bars([_stop("NVDA", 101.0), _stop("AMD", 45.0)], bars,
                     _snap({"NVDA": {"qty": 10, "market_value": 1100.0},
                            "AMD": {"qty": 20, "market_value": 1000.0}}))
    n = rows["NVDA"]["open_risk_gap_adjusted"]
    tail = tasks._name_gap_tail("NVDA", bars["NVDA"])
    assert n["read"] == "ok" and n["gap_p5_pct"] == tail["gap_p5_pct"] and n["n_gaps"] == 100
    want5 = tasks._gap_adjusted_open_risk(101.0, 110.0, {"qty": 10}, 10000.0, tail["gap_p5_pct"])
    assert n["gap_p5_frac"] == want5 and want5 > rows["NVDA"]["open_risk_to_stop_frac"]
    a = rows["AMD"]["open_risk_gap_adjusted"]
    assert a["gap_p5_frac"] == rows["AMD"]["open_risk_to_stop_frac"]   # small gaps: the stop binds
    book = rows["AMD"]["open_risk_book"]
    assert book["book_open_risk_gap_p5_frac"] == round(want5 + a["gap_p5_frac"], 6)
    assert book["n_gap_adjusted"] == {"p5": 2, "p1": 2}
    assert book["book_open_risk_to_stop_frac"] == round(0.009 + 0.01, 6)   # unchanged by the variant
    assert book["stop_coverage"].startswith("not_read")


def test_gap_adjusted_is_none_where_the_base_is_not_ok():
    rows = _run_bars([_stop("NVDA", None)], {"NVDA": _gap_bars(110.0, [-5.0, 1.0] * 10)},
                     _snap({"NVDA": {"qty": 10, "market_value": 1100.0}}))
    g = rows["NVDA"]["open_risk_gap_adjusted"]
    assert g["read"] == "no_stop" and g["gap_p5_frac"] is None and g["gap_p5_pct"] is not None
    assert rows["NVDA"]["open_risk_book"]["book_open_risk_gap_p5_frac"] is None
    rows = _run_bars([_stop("NVDA", 92.0)], {"NVDA": [{"date": "2026-11-25", "open": 110.0, "close": 110.0}]},
                     _snap({"NVDA": {"qty": 10, "market_value": 1100.0}}))
    assert rows["NVDA"]["open_risk_gap_adjusted"]["read"] == "no_gaps"
    assert rows["NVDA"]["open_risk_to_stop_frac"] == 0.018


def test_uncapped_weight_is_a_separate_book_term():
    rows = _run([_stop("NVDA", 92.0), _stop("AMD", None), _stop("GONE", None)],
                {"NVDA": 110.0, "AMD": 50.0, "GONE": 5.0},
                _snap({"NVDA": {"qty": 10, "market_value": 1100.0},
                       "AMD": {"qty": 20, "market_value": 1000.0},
                       "MSFT": {"qty": 5, "market_value": 2000.0},
                       "NOPX": {"qty": 3},
                       "FLAT": {"qty": 0, "market_value": 0.0}}))
    book = rows["NVDA"]["open_risk_book"]
    assert book["book_open_risk_to_stop_frac"] == 0.018                    # capped term only
    assert book["uncapped_weight_frac_by_cause"] == {"no_stop_row": 0.2, "no_stop_price": 0.1}
    assert book["book_uncapped_weight_frac"] == 0.3
    assert book["uncapped_tickers_by_cause"] == {"no_stop_row": ["MSFT"], "no_stop_price": ["AMD"]}
    assert book["n_uncapped_unpriced"] == 1                                # NOPX
    assert book["n_held_without_stop_row"] == 2                            # MSFT, NOPX
    assert rows["AMD"]["uncapped_weight_frac"] == 0.1
    assert "uncapped_weight_frac" not in rows["NVDA"]
    assert "uncapped_weight_frac" not in rows["GONE"]                      # stop row, not held


def test_uncapped_is_none_on_a_bad_nav_or_snapshot_and_zero_when_all_capped():
    rows = _run([_stop("NVDA", 92.0)], {"NVDA": 110.0},
                _snap({"NVDA": {"qty": 10}, "MSFT": {"qty": 5, "market_value": 2000.0}}, pv=0.0))
    assert rows["NVDA"]["open_risk_book"]["book_uncapped_weight_frac"] is None
    rows = _run([_stop("NVDA", 92.0)], {"NVDA": 110.0}, snap=None)
    assert rows["NVDA"]["open_risk_book"]["book_uncapped_weight_frac"] is None
    rows = _run([_stop("NVDA", 92.0)], {"NVDA": 110.0}, _snap({"NVDA": {"qty": 10, "market_value": 1100.0}}))
    assert rows["NVDA"]["open_risk_book"]["book_uncapped_weight_frac"] == 0.0


def test_the_additions_carry_no_price_qty_or_nav():
    rows = _run_bars([_stop("NVDA", 101.0), _stop("AMD", None)],
                     {"NVDA": _gap_bars(110.0, [-12.0, 1.0] * 30), "AMD": _gap_bars(50.0, [0.1] * 10)},
                     _snap({"NVDA": {"qty": 10, "market_value": 1100.0},
                            "AMD": {"qty": 20, "market_value": 1000.0},
                            "MSFT": {"qty": 7, "market_value": 2345.0}}, pv=12345.0))
    for t in ("NVDA", "AMD"):
        text = json.dumps({k: rows[t].get(k) for k in
                           ("open_risk_gap_adjusted", "uncapped_weight_frac", "open_risk_book")})
        for v in ("12345", "1100", "2345", "110.0", "101.0", '"qty"', '"market_value"'):
            assert v not in text, (t, v)
