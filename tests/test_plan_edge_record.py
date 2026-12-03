"""Plan rung-edge record (config PLAN_EDGE_RECORD_ENABLED), record only.

plan-identity-design.md: on a sparse ladder the t1 / add_trigger rung is
picked by a 1-ATR edge, so a fraction of an ATR in the live price moves t1
by a whole rung. Three records, none of which changes a level, a relation,
plan_says, the revise rule or a gate:

(1) compile_plan's output: rung_count and the price's distance from the two
    edges in ATRs (t1_edge_margin_atr, t1_edge_inside_atr,
    stop_edge_margin_atr, stop_edge_inside_atr). No read.
(2) An OPEN/ADD against an active plan: price_vs_add_trigger_now_pct beside
    price_vs_add_trigger_pct; one ladder read, which a REVISE reuses.
(3) A plan-writing verdict (NEW_PLAN, SEEDED, REVISE): ladder_snapshot, the
    rungs as ATR offsets from the verdict's price, with types.

No broker, DB or LLM.
"""
import json
import pathlib
import sys
from datetime import datetime, timezone
from unittest.mock import patch

import pytest

import config
import test_plans as _tp
from agents import plans

ROOT = pathlib.Path(__file__).resolve().parents[1]
PARSED, NOW, TODAY = _tp.PARSED, _tp.NOW, _tp.TODAY
PRICE, ATR = 540.0, 50.0
STOP = {"entry_price": 500.0, "stop_price": 450.0, "thesis_bucket": "Compounder"}
LADDER_AT = datetime(2026, 10, 28, 22, 16, tzinfo=timezone.utc)


def _rung(off, types):
    p = round(PRICE + off * ATR, 2)
    return {"price": p, "band_low": round(p - 0.25 * ATR, 2), "band_high": round(p + 0.25 * ATR, 2),
            "types": list(types)}


# The NVDA 11-27 shape, in ATRs from PRICE: one support rung, one rung just
# above the price, ma21 1.14 ATR up, and one merged confluence rung 3.6 up.
RUNGS = [_rung(-1.75, ["52w_low", "swing_low"]), _rung(0.10, ["ma10", "swing_low", "volume_node"]),
         _rung(1.14, ["ma21"]), _rung(3.60, ["52w_high", "ma150", "ma200", "ma50", "swing_high"])]
LADDER = {"atr": ATR, "fair_value_blended": 640.0, "rungs": RUNGS, "computed_at": LADDER_AT}
EDGE_KEYS = set(plans._RUNG_EDGE_KEYS)
BASIS_KEYS = set(plans._PRICE_BASIS_KEYS)
NOW_KEYS = {"price_vs_add_trigger_now_pct", "add_trigger_now_status"} | BASIS_KEYS
SNAP_KEYS = set(plans._LADDER_SNAPSHOT_KEYS)


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setattr(config, "PLAN_EDGE_RECORD_ENABLED", True)
    with patch("tasks._broker_held", return_value=(None, "no_snapshot", {})), \
         patch("db.outcome_closed_since", return_value=None):
        yield


def _off(monkeypatch):
    monkeypatch.setattr(config, "PLAN_EDGE_RECORD_ENABLED", False)


def _dump(d):
    return json.dumps(d, sort_keys=True, default=str)


def _strip(d, keys):
    return {k: v for k, v in d.items() if k not in keys}


# --- (1) compile_plan's edges ---------------------------------------------------

def test_edges_on_the_four_rung_ladder():
    p = plans.compile_plan(PARSED, PRICE, LADDER, None, TODAY)
    assert p["t1"] == RUNGS[2]["price"] and p["add_trigger"] == RUNGS[2]["band_high"]
    assert p["rung_count"] == 4
    assert p["t1_edge_margin_atr"] == 0.14      # ma21 clears price + 1 ATR by 0.14 ATR
    assert p["t1_edge_inside_atr"] == 0.9       # the rung at +0.10 sits 0.9 ATR under that edge
    assert p["stop_edge_margin_atr"] == 0.75    # the support rung is 0.75 ATR under price - 1 ATR
    assert p["stop_edge_inside_atr"] == 1.1     # the +0.10 rung is 1.1 ATR above that edge


def test_a_small_price_rise_flips_t1_and_the_record_shows_why():
    """Plan 58's case: 0.16 ATR higher, ma21 falls inside the edge and t1
    jumps to the confluence rung; t1_edge_inside_atr is the small number."""
    hi = PRICE + 0.16 * ATR
    p = plans.compile_plan(PARSED, hi, LADDER, None, TODAY)
    assert p["t1"] == RUNGS[3]["price"] and p["add_trigger"] == RUNGS[3]["band_high"]
    assert p["t1_edge_inside_atr"] == 0.02
    assert p["t1_edge_margin_atr"] == round((RUNGS[3]["price"] - (hi + ATR)) / ATR, 3)


def test_a_rung_exactly_on_the_edge_is_t1_with_margin_zero():
    lad = {**LADDER, "rungs": [_rung(1.0, ["ma21"]), _rung(-1.0, ["ma50"])]}
    p = plans.compile_plan(PARSED, PRICE, lad, None, TODAY)
    assert p["t1"] == lad["rungs"][0]["price"] and p["t1_edge_margin_atr"] == 0.0
    assert p["stop_edge_margin_atr"] == 0.0
    assert p["t1_edge_inside_atr"] == 2.0        # the -1 ATR rung is the highest under +1 ATR
    assert p["stop_edge_inside_atr"] == 2.0


@pytest.mark.parametrize("ladder,want", [
    (None, {"rung_count": None}),
    ({**LADDER, "atr": 0}, {"rung_count": 4}),
    ({**LADDER, "atr": None}, {"rung_count": 4}),
    ({**LADDER, "rungs": []}, {"rung_count": 0}),
])
def test_no_ladder_or_no_atr_gives_none(ladder, want):
    p = plans.compile_plan(PARSED, PRICE, ladder, None, TODAY)
    assert {k: p[k] for k in EDGE_KEYS} == {**{k: None for k in EDGE_KEYS}, **want}


def test_no_rung_on_a_side_gives_none_on_that_side():
    lad = {**LADDER, "rungs": [_rung(-1.75, ["52w_low"])]}
    p = plans.compile_plan(PARSED, PRICE, lad, None, TODAY)
    assert p["t1_edge_margin_atr"] is None and p["stop_edge_inside_atr"] is None
    assert p["stop_edge_margin_atr"] == 0.75 and p["t1_edge_inside_atr"] == 2.75


@pytest.mark.parametrize("ladder", [LADDER, None, {**LADDER, "atr": 0},
                                    {**LADDER, "rungs": RUNGS[:1]}])
@pytest.mark.parametrize("price", [PRICE, PRICE + 0.16 * ATR, 470.0, 700.0])
def test_off_gives_byte_identical_output_and_on_only_adds_the_keys(monkeypatch, ladder, price):
    on = plans.compile_plan(PARSED, price, ladder, 500.0, TODAY)
    _off(monkeypatch)
    off = plans.compile_plan(PARSED, price, ladder, 500.0, TODAY)
    assert not EDGE_KEYS & set(off)
    assert json.dumps(_strip(on, EDGE_KEYS)) == json.dumps(off)       # same keys, values, order
    assert list(on)[:len(off)] == list(off)


def test_a_failing_edge_record_costs_nothing():
    with patch.object(plans, "_rung_edge_record", side_effect=RuntimeError("x")):
        p = plans.compile_plan(PARSED, PRICE, LADDER, None, TODAY)
    assert p["edge_record_error"] == "RuntimeError" and p["t1"] == RUNGS[2]["price"]
    with patch.dict(sys.modules, {"config": None}):
        q = plans.compile_plan(PARSED, PRICE, LADDER, None, TODAY)
    assert q["t1"] == RUNGS[2]["price"] and "t1_edge_margin_atr" not in q


@pytest.mark.parametrize("rungs", [[{"price": None}], [{"price": "x"}], [{}], [{"price": float("nan")}]])
def test_the_edge_helper_never_raises(rungs):
    out = plans._rung_edge_record(PRICE, ATR, rungs, True)
    assert set(EDGE_KEYS) <= set(out) and out["rung_count"] == 1
    assert out["t1_edge_margin_atr"] is None
    bad = plans._rung_edge_record("y", "z", None, True)
    assert set(bad) >= EDGE_KEYS and bad["edge_record_error"] == "TypeError"


# --- (2) add_trigger_now ------------------------------------------------------

def _plan(**kw):
    """The active plan, its add_trigger compiled at a price inside the edge
    (the confluence rung's band_high, as plan 58's was)."""
    return _tp._plan(add_trigger=RUNGS[3]["band_high"], t1=RUNGS[3]["price"], **kw)


def _obs(action="ADD", parsed=PARSED, ladder=LADDER, ladder_exc=None, plan=None, price=PRICE,
         stop=STOP, active=True):
    lad = ({"side_effect": ladder_exc} if ladder_exc else {"return_value": ladder})
    with patch("db.get_position_stop", return_value=stop), \
         patch("db.get_active_plan", return_value=(plan or _plan()) if active else None), \
         patch("db.touch_plan"), patch("db.insert_plan", return_value=8) as ins, \
         patch("db.get_trade_ladder", **lad) as read:
        brief = f"Current Price: ${price:.2f}" if price else "no price"
        r = plans.observe("NVDA", parsed, action, 7, brief, now=NOW)
    return r, (ins.call_args.args[0] if ins.called else None), read.call_count


def test_an_add_records_both_triggers_and_follows_as_before(monkeypatch):
    r, _, reads = _obs()
    assert r["relation"] == "FOLLOW" and r["add_under_hold_plan"] is True
    assert r["price_vs_add_trigger_pct"] == round((PRICE - RUNGS[3]["band_high"]) / RUNGS[3]["band_high"] * 100, 2)
    assert r["price_vs_add_trigger_now_pct"] == round((PRICE - RUNGS[2]["band_high"]) / RUNGS[2]["band_high"] * 100, 2)
    assert r["add_trigger_now_status"] == "ok" and reads == 1
    assert r["price_vs_add_trigger_pct"] < -20 < r["price_vs_add_trigger_now_pct"] < -10
    _off(monkeypatch)
    off, _, off_reads = _obs()
    assert off_reads == 0 and not NOW_KEYS & set(off)
    assert _dump(_strip(r, NOW_KEYS | {"level_dispersion"})) == _dump(_strip(off, {"level_dispersion"}))


@pytest.mark.parametrize("price", [PRICE, PRICE + 0.16 * ATR, 470.0, 520.0, 600.0, 650.0])
def test_add_trigger_now_is_never_at_or_above_zero(price):
    """By construction: the trigger is a band_high at or above price + ATR."""
    r, _, _ = _obs(price=price)
    if r["add_trigger_now_status"] == "ok":
        assert r["price_vs_add_trigger_now_pct"] < 0
    else:
        assert r["price_vs_add_trigger_now_pct"] is None


def test_no_raw_level_on_the_verdict():
    r, _, _ = _obs()
    new = {k: r[k] for k in NOW_KEYS}
    assert set(new) == NOW_KEYS
    for rung in RUNGS:
        assert str(rung["band_high"]) not in _dump(new) and str(rung["price"]) not in _dump(new)


def test_a_revise_reads_the_ladder_once_and_writes_the_same_row(monkeypatch):
    parsed = {**PARSED, "valuation": {"bull_case_target": "$650", "downside_scenario": "$400"}}
    r, row, reads = _obs(parsed=parsed)
    assert r["relation"] == "REVISE" and reads == 1
    assert r["add_trigger_now_status"] == "ok"
    assert row["add_trigger"] == RUNGS[2]["band_high"]   # the revision compiles the same level
    _off(monkeypatch)
    off, off_row, off_reads = _obs(parsed=parsed)
    assert off_reads == 1 and _dump(row) == _dump(off_row)
    assert _dump(_strip(r, NOW_KEYS | SNAP_KEYS | {"level_dispersion"})) == \
        _dump(_strip(off, {"level_dispersion"}))


def test_a_failed_ladder_read_on_a_revise_is_that_reads_failure(monkeypatch):
    parsed = {**PARSED, "valuation": {"bull_case_target": "$650", "downside_scenario": "$400"}}
    r, row, reads = _obs(parsed=parsed, ladder_exc=RuntimeError("ladder down"))
    assert reads == 1 and r["relation"] == "REVISE" and r["new_plan_id"] == 8
    assert r["add_trigger_now_status"] == "error:RuntimeError"
    assert r["price_vs_add_trigger_now_pct"] is None and "add_trigger" not in row
    assert r["ladder_snapshot"] is None and r["ladder_snapshot_status"] == "error:RuntimeError"
    _off(monkeypatch)
    off, off_row, off_reads = _obs(parsed=parsed, ladder_exc=RuntimeError("ladder down"))
    assert off_reads == 1 and _dump(row) == _dump(off_row)


@pytest.mark.parametrize("ladder,status", [
    (None, "no_ladder"),
    ({**LADDER, "rungs": RUNGS[:2]}, "no_rung"),        # nothing at or above price + 1 ATR
    ({**LADDER, "atr": 0}, "no_atr"),
    ({**LADDER, "atr": None}, "no_atr"),
    ({**LADDER, "atr": float("nan")}, "no_atr"),
    ({**LADDER, "rungs": [{k: v for k, v in r.items() if k != "band_high"} for r in RUNGS]}, "no_band"),
])
def test_statuses(ladder, status):
    r, _, reads = _obs(ladder=ladder)
    assert r["add_trigger_now_status"] == status and r["price_vs_add_trigger_now_pct"] is None
    assert reads == 1 and r["relation"] == "FOLLOW"


def test_hold_and_no_price_add_nothing_and_read_nothing():
    hold, _, reads = _obs(action="HOLD")
    assert not NOW_KEYS & set(hold) and reads == 0
    direct, ladder = plans._add_trigger_now_record("NVDA", PARSED, None, TODAY)
    assert direct == {"price_vs_add_trigger_now_pct": None, "add_trigger_now_status": "no_price",
                      "quote_vs_ladder_close_pct": None, "quote_session": None}
    assert ladder is plans._LADDER_UNREAD


def test_the_add_record_never_raises():
    with patch("db.get_trade_ladder", return_value=LADDER), \
         patch.object(plans, "compile_plan", side_effect=ValueError("x")):
        rec, ladder = plans._add_trigger_now_record("NVDA", PARSED, PRICE, TODAY)
    assert rec == {"price_vs_add_trigger_now_pct": None, "add_trigger_now_status": "error:ValueError",
                   "quote_vs_ladder_close_pct": None, "quote_session": None}
    with patch.dict(sys.modules, {"config": None}):
        rec, ladder = plans._add_trigger_now_record("NVDA", PARSED, PRICE, TODAY)
    assert rec["add_trigger_now_status"].startswith("error:") and ladder is plans._LADDER_UNREAD


# --- (3) the ladder snapshot ---------------------------------------------------

def _want_snapshot(price=PRICE):
    off = lambda v: round((v - price) / ATR, 3)
    return {"price_basis": "verdict_price", "ladder_computed_at": LADDER_AT.isoformat(),
            "atr_pct": round(ATR / price * 100, 3), "rung_count": 4,
            "rungs": [{"offset_atr": off(r["price"]), "band_low_atr": off(r["band_low"]),
                       "band_high_atr": off(r["band_high"]), "types": r["types"]} for r in RUNGS],
            "quote_vs_ladder_close_pct": None,       # LADDER has no current_price
            "quote_session": "rth"}                  # NOW is 11:00 ET on a weekday


def test_new_plan_carries_the_snapshot(monkeypatch):
    r, row, reads = _obs(action="OPEN", stop=None, active=False)
    assert r["relation"] == "NEW_PLAN" and reads == 1
    assert r["ladder_snapshot_status"] == "ok" and r["ladder_snapshot"] == _want_snapshot()
    assert [x["offset_atr"] for x in r["ladder_snapshot"]["rungs"]] == [-1.75, 0.1, 1.14, 3.6]
    json.dumps(r["ladder_snapshot"])                       # plain JSON, no default= needed
    _off(monkeypatch)
    off, off_row, off_reads = _obs(action="OPEN", stop=None, active=False)
    assert off_reads == 1 and _dump(row) == _dump(off_row)
    assert _dump(_strip(r, SNAP_KEYS | {"level_dispersion"})) == _dump(_strip(off, {"level_dispersion"}))


@pytest.mark.parametrize("action,stop,relation", [("OPEN", None, "NEW_PLAN"), ("HOLD", STOP, "SEEDED")])
def test_a_failed_ladder_read_gives_an_error_snapshot_status(monkeypatch, action, stop, relation):
    r, row, reads = _obs(action=action, stop=stop, active=False, ladder_exc=RuntimeError("down"))
    assert r["relation"] == relation and reads == 1 and "add_trigger" not in row
    assert r["ladder_snapshot"] is None and r["ladder_snapshot_status"] == "error:RuntimeError"
    _off(monkeypatch)
    off, off_row, _ = _obs(action=action, stop=stop, active=False, ladder_exc=RuntimeError("down"))
    assert _dump(row) == _dump(off_row) and not SNAP_KEYS & set(off)


def test_a_failure_after_the_snapshot_keeps_it():
    """compile_plan failing after a good read: the snapshot already set stays."""
    seen = {}
    with patch("db.get_trade_ladder", return_value=LADDER), \
         patch.object(plans, "compile_plan", side_effect=ValueError("x")):
        row = plans._with_levels({"ticker": "NVDA"}, PARSED, PRICE, "NVDA", TODAY, seen=seen)
    assert row == {"ticker": "NVDA"} and seen["ladder_snapshot_status"] == "ok"


def test_seeded_snapshot_is_against_the_verdict_price_not_the_entry():
    r, row, _ = _obs(action="HOLD", active=False)
    assert r["relation"] == "SEEDED" and row["entry_price"] == 500.0
    assert r["ladder_snapshot"] == _want_snapshot(PRICE)


def test_revise_carries_the_new_revisions_snapshot():
    parsed = {**PARSED, "valuation": {"bull_case_target": "$650", "downside_scenario": "$400"}}
    r, _, _ = _obs(parsed=parsed)
    assert r["relation"] == "REVISE" and r["ladder_snapshot"] == _want_snapshot()


def test_follow_carries_no_snapshot():
    r, _, _ = _obs()
    assert r["relation"] == "FOLLOW" and not SNAP_KEYS & set(r)


@pytest.mark.parametrize("ladder,status", [(None, "no_ladder"), ({**LADDER, "atr": 0}, "no_atr")])
def test_snapshot_statuses(ladder, status):
    r, _, _ = _obs(action="OPEN", stop=None, active=False, ladder=ladder)
    assert r["ladder_snapshot"] is None and r["ladder_snapshot_status"] == status
    assert plans._ladder_snapshot_record(LADDER, None) == {"ladder_snapshot": None,
                                                            "ladder_snapshot_status": "no_price"}


def test_snapshot_has_no_price_or_level():
    """Every number is an ATR offset, a percent or a count: none is a price
    (every price here is 400 or more, the ATR 50)."""
    snap = _obs(action="OPEN", stop=None, active=False)[0]["ladder_snapshot"]
    nums = []

    def walk(v):
        if isinstance(v, dict):
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)
        elif isinstance(v, (int, float)) and not isinstance(v, bool):
            nums.append(v)
    walk(snap)
    assert nums and all(abs(v) < 20 for v in nums)


def test_snapshot_never_raises():
    assert plans._ladder_snapshot_record({"atr": ATR, "rungs": 5}, PRICE)["ladder_snapshot_status"] \
        .startswith("error:")
    odd = plans._ladder_snapshot_record({"atr": ATR, "rungs": [{"price": "x"}, {"price": 500}]}, PRICE)
    assert odd["ladder_snapshot_status"] == "ok" and odd["ladder_snapshot"]["rung_count"] == 2
    assert [x["offset_atr"] for x in odd["ladder_snapshot"]["rungs"]] == [-0.8]


def test_off_adds_no_snapshot(monkeypatch):
    _off(monkeypatch)
    assert plans._ladder_snapshot_record(LADDER, PRICE) == {}
    assert plans._add_trigger_now_record("NVDA", PARSED, PRICE, TODAY) == ({}, plans._LADDER_UNREAD)
    r, _, _ = _obs(action="OPEN", stop=None, active=False)
    assert not SNAP_KEYS & set(r)


# --- config, registry, readers --------------------------------------------------

def test_the_switch_is_on_and_not_from_env():
    src = (ROOT / "config.py").read_text()
    assert "\nPLAN_EDGE_RECORD_ENABLED = True\n" in src
    assert 'getenv("PLAN_EDGE_RECORD_ENABLED"' not in src
    from agents import analyst
    assert "PLAN_EDGE_RECORD_ENABLED" not in analyst._config_env_record().get("env_set", ())


def test_the_registry_stages():
    import importlib.util
    spec = importlib.util.spec_from_file_location("src", ROOT / "scripts" / "shadow_registry_check.py")
    src = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(src)
    by = {s["stage"]: s for s in src.STAGES}
    for name in ("plan_edge_compiled", "plan_add_trigger_now", "plan_ladder_snapshot"):
        assert by[name]["switch"] == "PLAN_EDGE_RECORD_ENABLED"
        assert by[name]["expect_rows"] == "conditional"
    assert by["plan_edge_compiled"]["trigger"] == src._BUY_APPROVALS
    assert by["plan_edge_compiled"]["sources"] == ((src._APR, "risk_json->'plan_compiled' ? 'rung_count'"),)
    assert by["plan_add_trigger_now"]["sources"] == \
        ((src._SIG, "provenance->'plan' ? 'add_trigger_now_status'"),)
    assert by["plan_ladder_snapshot"]["sources"] == \
        ((src._SIG, "provenance->'plan' ? 'ladder_snapshot_status'"),)


def test_nothing_reads_the_new_keys():
    """Tripwire: whoever adds a reader (a readout, a gate) updates this."""
    allowed = {"agents/plans.py", "config.py", "scripts/shadow_registry_check.py",
               "scripts/plan_revision_readout.py"}   # offline readout (read-only)
    keys = ("t1_edge_margin_atr", "t1_edge_inside_atr", "stop_edge_margin_atr",
            "stop_edge_inside_atr", "rung_count", "add_trigger_now", "ladder_snapshot",
            "quote_vs_ladder_close_pct", "quote_session")
    files = list(ROOT.glob("*.py")) + list((ROOT / "agents").rglob("*.py")) + \
        list((ROOT / "scripts").rglob("*.py"))
    found = {str(p.relative_to(ROOT)) for p in files
             if any(k in p.read_text(errors="ignore") for k in keys)}
    assert found <= allowed and "agents/plans.py" in found


# --- (4) the price basis (eng-candidates 2026-11-27 #3) ---------------------------

CLOSE = 520.0                       # the ladder build's last close; PRICE is 3.85% above it
LADDER_C = {**LADDER, "current_price": CLOSE}
PCT = round((PRICE / CLOSE - 1) * 100, 2)


def test_the_snapshot_and_the_add_record_carry_the_quote_vs_the_ladder_close():
    r, _, _ = _obs(action="OPEN", stop=None, active=False, ladder=LADDER_C)
    assert r["ladder_snapshot"]["quote_vs_ladder_close_pct"] == PCT == 3.85
    assert r["ladder_snapshot"]["quote_session"] == "rth"
    r, _, reads = _obs(ladder=LADDER_C)
    assert (r["quote_vs_ladder_close_pct"], r["quote_session"], reads) == (PCT, "rth", 1)
    parsed = {**PARSED, "valuation": {"bull_case_target": "$650", "downside_scenario": "$400"}}
    r, _, reads = _obs(parsed=parsed, ladder=LADDER_C)
    assert r["relation"] == "REVISE" and reads == 1
    assert r["ladder_snapshot"]["quote_vs_ladder_close_pct"] == r["quote_vs_ladder_close_pct"] == PCT


@pytest.mark.parametrize("at,label", [
    (datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc), "pre_open"),     # 08:00 ET
    (datetime(2026, 10, 29, 13, 29, 59, tzinfo=timezone.utc), "pre_open"),  # 09:29:59 ET
    (datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc), "rth"),          # 13:00 ET, early close
    (datetime(2026, 10, 29, 13, 30, tzinfo=timezone.utc), "rth"),         # 09:30 ET, the open
    (datetime(2026, 10, 29, 20, 0, tzinfo=timezone.utc), "rth"),          # 16:00 ET, the close
    (datetime(2026, 10, 29, 20, 1, tzinfo=timezone.utc), "after_close"),
    (datetime(2026, 11, 27, 18, 30, tzinfo=timezone.utc), "after_close"), # 13:30 ET, early close
    (datetime(2026, 11, 26, 15, 0, tzinfo=timezone.utc), "closed_day"),   # Thanksgiving
    (datetime(2026, 10, 31, 15, 0, tzinfo=timezone.utc), "closed_day"),   # Saturday
    (datetime(2029, 1, 3, 15, 0, tzinfo=timezone.utc), None),             # past the calendar
])
def test_quote_session_matches_market_session(at, label):
    import market_data
    assert plans._quote_session(at) == label
    if label is not None:
        assert market_data.market_session(at) == label


def test_quote_session_is_the_verdicts_time():
    pre = datetime(2026, 10, 29, 12, 0, tzinfo=timezone.utc)
    with patch("db.get_position_stop", return_value=STOP), \
         patch("db.get_active_plan", return_value=_plan()), \
         patch("db.touch_plan"), patch("db.get_trade_ladder", return_value=LADDER_C):
        r = plans.observe("NVDA", PARSED, "ADD", 7, f"Current Price: ${PRICE:.2f}", now=pre)
    assert r["quote_session"] == "pre_open" and r["quote_vs_ladder_close_pct"] == PCT


@pytest.mark.parametrize("close", [None, 0, -5.0, float("nan"), float("inf"), "x"])
def test_no_usable_ladder_close_gives_none(close):
    r, _, _ = _obs(ladder={**LADDER, "current_price": close})
    assert r["quote_vs_ladder_close_pct"] is None and r["quote_session"] == "rth"
    assert plans._price_basis_record({"current_price": close}, PRICE, None) == \
        {"quote_vs_ladder_close_pct": None, "quote_session": None}


def test_the_basis_is_on_every_add_status_and_reads_nothing_new():
    for ladder in (None, {**LADDER_C, "atr": 0}, {**LADDER_C, "rungs": RUNGS[:2]}):
        r, _, reads = _obs(ladder=ladder)
        assert BASIS_KEYS <= set(r) and reads == 1
    r, _, _ = _obs(ladder={**LADDER_C, "atr": 0})
    assert r["add_trigger_now_status"] == "no_atr" and r["quote_vs_ladder_close_pct"] == PCT
    r, _, _ = _obs(ladder=None)
    assert r["quote_vs_ladder_close_pct"] is None and r["quote_session"] == "rth"


def test_the_basis_stores_no_price():
    r, _, _ = _obs(action="OPEN", stop=None, active=False, ladder=LADDER_C)
    text = _dump({k: r["ladder_snapshot"][k] for k in BASIS_KEYS}) + _dump({k: r[k] for k in NOW_KEYS if k in r})
    for raw in (str(CLOSE), str(PRICE), "520", "540"):
        assert raw not in text


def test_off_adds_no_basis(monkeypatch):
    _off(monkeypatch)
    r, _, _ = _obs(ladder=LADDER_C)
    assert not BASIS_KEYS & set(r)
    r, _, _ = _obs(action="OPEN", stop=None, active=False, ladder=LADDER_C)
    assert "ladder_snapshot" not in r


def test_the_basis_helper_never_raises():
    class Bad:
        def astimezone(self, *_a):
            raise RuntimeError("x")
    assert plans._quote_session(Bad()) is None and plans._quote_session("now") is None
    assert plans._price_basis_record("not a dict", PRICE, Bad()) == \
        {"quote_vs_ladder_close_pct": None, "quote_session": None}


def test_a_failure_after_the_ladder_read_keeps_the_basis():
    at = datetime(2026, 10, 29, 15, 0, tzinfo=timezone.utc)
    with patch("db.get_trade_ladder", return_value=LADDER_C), \
         patch.object(plans, "compile_plan", side_effect=ValueError("x")):
        rec, ladder = plans._add_trigger_now_record("NVDA", PARSED, PRICE, TODAY, now=at)
    assert rec["add_trigger_now_status"] == "error:ValueError" and ladder is LADDER_C
    assert (rec["quote_vs_ladder_close_pct"], rec["quote_session"]) == (PCT, "rth")


def test_at_the_close_quote_session_is_rth_and_session_open_is_false():
    """Each follows its source: market_session counts the close in,
    is_regular_session leaves it out (review of 9a275e56)."""
    from zoneinfo import ZoneInfo
    from market_calendar import is_regular_session
    et = ZoneInfo("America/New_York")
    for at in (datetime(2026, 10, 29, 20, 0, tzinfo=timezone.utc),       # 16:00:00 ET
               datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)):      # 13:00:00 ET, early close
        assert plans._quote_session(at) == "rth" and is_regular_session(at.astimezone(et)) is False


def test_past_the_calendar_quote_session_is_none_while_market_session_labels():
    import market_data
    at = datetime(2029, 1, 3, 15, 0, tzinfo=timezone.utc)
    assert plans._quote_session(at) is None and market_data.market_session(at) == "rth"


def test_a_naive_datetime_gives_no_session():
    assert plans._quote_session(datetime(2026, 10, 29, 11, 0)) is None
