"""pairs_checked / pairs_skipped on correlation_cut (audit 2026-11-27-0053
#6), record only: check_correlation reports, from the bars it already
fetched, which held names it compared the candidate with and which pairs
_price_correlation gave no correlation for (so they counted as uncorrelated),
with a reason count and tickers. The check's decision, the 25% cut and the
size are unchanged. No broker, DB or LLM."""
import ast
import inspect
import math
import pathlib
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

import config
import risk_manager
from agents import crew

ROOT = pathlib.Path(__file__).resolve().parents[1]
NEW_KEYS = ("pairs_basis", "pairs_checked", "pairs_skipped", "skip_reasons", "skipped_with",
            "not_checked", "self_pair", "self_pair_counted", "pairs_error")
REASONS = {"too_few_bars": 0, "nonfinite": 0, "zero_variance": 0, "other": 0}


@pytest.fixture(autouse=True)
def _on(monkeypatch):
    monkeypatch.setattr(config, "CORRELATION_PAIRS_RECORD_ENABLED", True)


def _dates(n):
    # n consecutive calendar days from 2026-08-01 (date strings, oldest first).
    from datetime import date, timedelta
    d0 = date(2026, 8, 1)
    return [(d0 + timedelta(days=i)).isoformat() for i in range(n)]


def _bars(n=90, seed=1, scale=1.0, base=100.0, nan_at=(), close_at=None):
    """n {date, close} rows (a deterministic wiggle; the same seed gives the
    same return path, so two series with one seed correlate at 1)."""
    rets = [scale * 0.01 * math.sin(seed * 0.7 + i * 1.3) for i in range(n)]
    closes, p = [], base
    for r in rets:
        p *= 1 + r
        closes.append(p)
    rows = [{"date": d, "open": c, "high": c, "low": c, "close": c, "volume": 1}
            for d, c in zip(_dates(n), closes)]
    for i in nan_at:
        rows[i]["close"] = float("nan")
    for i, v in (close_at or {}).items():
        rows[i]["close"] = v
    return rows


# SNDK-like: two NaN closes inside the 90 rows (11-20 and 11-25 in the audit).
SNDK = _bars(seed=1, nan_at=(80, 85))


def _rm(held):
    client = MagicMock()
    client.get_all_positions.return_value = [MagicMock(symbol=s) for s in held]
    rm = risk_manager.RiskManager.__new__(risk_manager.RiskManager)
    rm._client = client
    return rm


def _check(ticker, bulk, held, on=True, monkeypatch=None):
    with patch.object(config, "CORRELATION_PAIRS_RECORD_ENABLED", on), \
         patch("db.get_price_history_bulk", return_value=bulk) as gb:
        out = _rm(held).check_correlation(ticker)
    return out, gb


def _without_pairs(d):
    return {k: v for k, v in d.items() if k not in ("pairs", "pairs_error")}


# --- the skip reason ------------------------------------------------------------

@pytest.mark.parametrize("a,b,reason", [
    (_bars(14), _bars(14, seed=2), "too_few_bars"),                     # 14 common dates
    (_bars(20, close_at={i: 0.0 for i in range(1, 11)}), _bars(20, seed=2), "too_few_bars"),
    (_bars(30, close_at={5: 0.0}), _bars(30, seed=2), "other"),         # a dropped return
    (_bars(30, nan_at=(20,)), _bars(30, seed=2), "nonfinite"),
    (_bars(30), _bars(30, seed=2, nan_at=(3,)), "nonfinite"),
    (_bars(30, close_at={10: float("inf")}), _bars(30, seed=2), "nonfinite"),
    ([{"date": d, "close": 50.0} for d in _dates(30)], _bars(30, seed=2), "zero_variance"),
    (_bars(30), [{"date": d, "close": 7.0} for d in _dates(30)], "zero_variance"),
])
def test_each_reason_is_a_none_from_price_correlation(a, b, reason):
    assert risk_manager._price_correlation(a, b) is None
    assert risk_manager._correlation_skip_reason(a, b) == reason


def test_the_reason_never_raises():
    assert risk_manager._correlation_skip_reason([{"date": "x"}], None) == "other"
    assert risk_manager._correlation_skip_reason(
        [{"date": d, "close": "a"} for d in _dates(20)], _bars(20)) == "other"


def test_dates_only_in_one_series_are_not_common():
    a = _bars(40)
    b = [r for r in _bars(40, seed=2)][-14:]
    assert risk_manager._price_correlation(a, b) is None
    assert risk_manager._correlation_skip_reason(a, b) == "too_few_bars"


# --- check_correlation: on vs off ---------------------------------------------------

HELD = ["NVDA", "AMD", "MU", "NEWCO"]


def _bulk(candidate):
    return {"SNDK": candidate, "NVDA": _bars(seed=1, base=180.0), "AMD": _bars(seed=1, base=120.0),
            "MU": _bars(seed=3), "NEWCO": _bars(10, seed=1)}


def test_the_sndk_case_every_pair_is_skipped_and_reads_uncorrelated():
    on, _ = _check("SNDK", _bulk(SNDK), HELD)
    assert on["reduce_by"] == 0 and on["shared_catalyst_count"] == 0
    assert on["note"].startswith("No high return-correlation")
    assert on["pairs"] == {"pairs_checked": 3, "pairs_skipped": 3,
                           "skip_reasons": {**REASONS, "nonfinite": 3},
                           "skipped_with": ["NVDA", "AMD", "MU"], "not_checked": ["NEWCO"],
                           "self_pair": False, "self_pair_counted": False}


@pytest.mark.parametrize("candidate", [SNDK, _bars(seed=1)], ids=["nan_bars", "clean"])
def test_the_decision_and_every_key_are_the_same_on_and_off(candidate):
    on, gon = _check("SNDK", _bulk(candidate), HELD, on=True)
    off, goff = _check("SNDK", _bulk(candidate), HELD, on=False)
    assert "pairs" not in off and "pairs_error" not in off
    assert _without_pairs(on) == off
    assert set(on) == set(off) | {"pairs"}
    assert gon.call_args_list == goff.call_args_list and gon.call_count == 1   # no new read


def test_the_clean_case_cuts_25_and_skips_nothing():
    on, _ = _check("SNDK", _bulk(_bars(seed=1)), HELD)
    assert on["reduce_by"] == 0.25 and on["correlations"] == {"NVDA": 1.0, "AMD": 1.0}
    assert on["pairs"]["pairs_checked"] == 3 and on["pairs"]["pairs_skipped"] == 0
    assert on["pairs"]["skip_reasons"] == REASONS and on["pairs"]["skipped_with"] == []


def test_a_nan_in_one_holding_skips_that_pair_only():
    bulk = _bulk(_bars(seed=1))
    bulk["AMD"] = _bars(seed=1, base=120.0, nan_at=(50,))
    on, _ = _check("SNDK", bulk, HELD)
    off, _ = _check("SNDK", bulk, HELD, on=False)
    assert on["pairs"]["skipped_with"] == ["AMD"] and on["pairs"]["skip_reasons"]["nonfinite"] == 1
    assert on["reduce_by"] == off["reduce_by"] == 0       # one correlated name left: no cut
    assert _without_pairs(on) == off


# --- the self pair (review S1): the loop compares an ADD's candidate with itself --

def _self_bulk():
    return {"SNDK": _bars(seed=1), "NVDA": _bars(seed=1, base=180.0), "MU": _bars(seed=3)}


def test_an_add_counts_its_own_pair_and_one_other_gives_the_cut():
    """SNDK held (an ADD): SNDK vs SNDK is r 1.0 and NVDA 1.0, so two
    correlated names and the 25% cut. Recorded, not changed (Luke's)."""
    on, _ = _check("SNDK", _self_bulk(), ["SNDK", "NVDA", "MU"])
    off, _ = _check("SNDK", _self_bulk(), ["SNDK", "NVDA", "MU"], on=False)
    assert on["reduce_by"] == 0.25 and on["correlations"] == {"SNDK": 1.0, "NVDA": 1.0}
    assert on["pairs"]["self_pair"] is True and on["pairs"]["self_pair_counted"] is True
    assert on["pairs"]["pairs_checked"] == 3 and on["pairs"]["pairs_skipped"] == 0
    assert _without_pairs(on) == off


def test_the_same_names_as_an_open_take_no_cut():
    on, _ = _check("SNDK", _self_bulk(), ["NVDA", "MU"])
    off, _ = _check("SNDK", _self_bulk(), ["NVDA", "MU"], on=False)
    assert on["reduce_by"] == 0 and on["correlations"] == {"NVDA": 1.0}
    assert on["pairs"]["self_pair"] is False and on["pairs"]["self_pair_counted"] is False
    assert on["pairs"]["pairs_checked"] == 2
    assert _without_pairs(on) == off


def test_a_self_pair_with_nan_bars_is_compared_but_not_counted():
    bulk = {"SNDK": SNDK, "NVDA": _bars(seed=1, base=180.0)}
    on, _ = _check("SNDK", bulk, ["SNDK", "NVDA"])
    assert on["reduce_by"] == 0
    assert on["pairs"]["self_pair"] is True and on["pairs"]["self_pair_counted"] is False
    assert on["pairs"]["skipped_with"] == ["SNDK", "NVDA"]


def test_a_held_name_the_loop_passes_over_is_not_a_self_pair():
    """The helper alone (check_correlation takes the sector fallback before
    the loop when the candidate has under 30 bars)."""
    bulk = {"SNDK": _bars(20), "NVDA": _bars(seed=1, base=180.0)}
    on = risk_manager._correlation_pairs_record("SNDK", ["SNDK", "NVDA"], bulk, 30, {})
    assert on["pairs"]["self_pair"] is False and on["pairs"]["not_checked"] == ["SNDK"]


def test_an_add_routes_with_self_pair_counted():
    on = _route(_real_corr_held(["SNDK", "NVDA", "MU"], True))
    cc = on["risk_json"]["correlation_cut"]
    assert cc["applied"] is True and cc["shares_after"] == 6
    assert cc["self_pair"] is True and cc["self_pair_counted"] is True


def test_the_record_is_built_after_the_decision_and_a_failure_is_its_class():
    with patch("risk_manager._correlation_skip_reason", side_effect=RuntimeError("x")):
        on, _ = _check("SNDK", _bulk(SNDK), HELD)
    off, _ = _check("SNDK", _bulk(SNDK), HELD, on=False)
    assert on["pairs"] is None and on["pairs_error"] == "RuntimeError"
    assert _without_pairs(on) == off


def test_the_record_holds_tickers_and_counts_only():
    on, _ = _check("SNDK", _bulk(SNDK), HELD)
    p = on["pairs"]
    assert all(isinstance(x, str) for x in p["skipped_with"] + p["not_checked"])
    assert all(isinstance(v, int) for v in [p["pairs_checked"], p["pairs_skipped"],
                                            *p["skip_reasons"].values()])


@pytest.mark.parametrize("case", ["positions_error", "no_positions", "sector_fallback"])
def test_other_paths_carry_no_pairs(case):
    rm = _rm(["AMD"])
    if case == "positions_error":
        rm._client.get_all_positions.side_effect = Exception("down")
    if case == "no_positions":
        rm._client.get_all_positions.return_value = []
    with patch("db.get_price_history_bulk", return_value={}), \
         patch("knowledge_loader.load_watchlist", return_value={}):
        out = rm.check_correlation("SNDK")
    assert "pairs" not in out and "pairs_error" not in out
    assert crew._correlation_pairs_keys(out)["pairs_basis"] == "not_computed"


def test_the_record_reads_nothing_and_decides_nothing():
    for fn in (risk_manager._correlation_skip_reason, risk_manager._correlation_pairs_record):
        src = inspect.getsource(fn)
        for bad in ("db.", "get_price_history", "reduce_by", "corr_threshold", "_client"):
            assert bad not in src, (fn.__name__, bad)
    src = inspect.getsource(risk_manager.RiskManager.check_correlation)
    # The decision is computed before the record and from the same lines as before.
    i = src.index("reduce_by = 0.25 if len(correlated) >= 2 else 0")
    assert i < src.index("_correlation_pairs_record(")
    assert src.count("_price_correlation(bulk[ticker], bulk[sym])") == 1


# --- crew: correlation_cut ------------------------------------------------------

def _sizing(shares=8, price=100.0):
    pv = 2_000.0
    return {"shares_initial": shares, "initial_dollar": shares * price, "position_size_pct": 0.25,
            "order_pct": round(shares * price / pv, 4), "initial_entry_pct": 0.55,
            "flags": [], "stop_loss_price": price * 0.9, "regime_multiplier": 0.6}


def _route(corr, price=100.0):
    """tests/test_regime_confidence_record.py's route harness."""
    result = {"ticker": "SNDK", "action": "OPEN", "conviction": 7,
              "thesis_bucket": "Accelerator", "reasoning": "r"}
    with ExitStack() as st:
        st.enter_context(patch("config.MICRO_TIER_NAME_CAP_ENABLED", False))
        st.enter_context(patch("db.has_active_approval", return_value=False))
        st.enter_context(patch("db.get_last_executed_approval", return_value=None))
        st.enter_context(patch("db.is_near_earnings", return_value=False))
        st.enter_context(patch("catalyst_service.gates.catalyst_gate_check",
                               return_value={"approved": True}))
        st.enter_context(patch("agents.crew._get_price", return_value=price))
        rm_cls = st.enter_context(patch("risk_manager.RiskManager"))
        lpa = st.enter_context(patch("db.log_pending_approval", return_value=-1))
        st.enter_context(patch("db.log_signal"))
        st.enter_context(patch("market_data.is_market_hours", return_value=True))
        st.enter_context(patch("alerts._send"))
        rm = rm_cls.return_value
        rm.size_position.side_effect = [_sizing()]
        rm.check_concentration.return_value = {"passed": True, "flags": [],
                                               "ai_infrastructure_total": 0,
                                               "ai_infra_size_cap_pct": None}
        rm.check_correlation.return_value = corr
        rm.micro_name_cap.return_value = None
        crew._route_to_approval(result, {"regime": "Neutral", "confidence": 10.0}, MagicMock())
    return lpa.call_args.kwargs


def _strip(kw):
    risk = dict(kw["risk_json"])
    risk["correlation_cut"] = {k: v for k, v in risk["correlation_cut"].items() if k not in NEW_KEYS}
    if isinstance(risk.get("arrival"), dict):
        risk["arrival"] = {k: v for k, v in risk["arrival"].items() if k != "sizing_at"}
    if isinstance(risk.get("price_source_buy"), dict):   # ticks every 6 s
        risk["price_source_buy"] = {k: v for k, v in risk["price_source_buy"].items()
                                    if k != "minutes_since_open"}
    return {**kw, "risk_json": risk}


def _real_corr(candidate, on):
    out, _ = _check("SNDK", _bulk(candidate), HELD, on=on)
    return out


def _real_corr_held(held, on):
    out, _ = _check("SNDK", _self_bulk(), held, on=on)
    return out


def test_correlation_cut_carries_the_pairs():
    kw = _route(_real_corr(SNDK, True))
    cc = kw["risk_json"]["correlation_cut"]
    assert cc["applied"] is False and cc["reduce_by"] == 0
    assert cc["pairs_basis"] == "returns" and cc["pairs_error"] is None
    assert cc["pairs_checked"] == 3 and cc["pairs_skipped"] == 3
    assert cc["skip_reasons"] == {**REASONS, "nonfinite": 3}
    assert cc["skipped_with"] == ["NVDA", "AMD", "MU"] and cc["not_checked"] == ["NEWCO"]
    assert cc["self_pair"] is False and cc["self_pair_counted"] is False


@pytest.mark.parametrize("case", ["nan_bars", "clean", "add_self_pair", "open_contrast"])
def test_the_approval_is_the_same_on_and_off(monkeypatch, case):
    def corr(on):
        if case in ("nan_bars", "clean"):
            return _real_corr(SNDK if case == "nan_bars" else _bars(seed=1), on)
        return _real_corr_held(["SNDK", "NVDA", "MU"] if case == "add_self_pair"
                               else ["NVDA", "MU"], on)
    on = _route(corr(True))
    monkeypatch.setattr(config, "CORRELATION_PAIRS_RECORD_ENABLED", False)
    off = _route(corr(False))
    assert not set(NEW_KEYS) & set(off["risk_json"]["correlation_cut"])
    assert _strip(on) == _strip(off)
    assert on["risk_json"]["shares_initial"] == off["risk_json"]["shares_initial"]
    assert on["size_pct"] == off["size_pct"] and on["stop_price"] == off["stop_price"]


def test_the_25_cut_is_unchanged():
    on = _route(_real_corr(_bars(seed=1), True))
    cc = on["risk_json"]["correlation_cut"]
    assert cc["applied"] is True and cc["shares_before"] == 8 and cc["shares_after"] == 6
    assert on["risk_json"]["shares_initial"] == 6
    assert cc["pairs_skipped"] == 0


def test_a_failed_record_is_none_plus_its_class():
    corr = {"shared_catalyst_count": 0, "note": "n", "reduce_by": 0, "correlations": {},
            "pairs": None, "pairs_error": "RuntimeError"}
    cc = _route(corr)["risk_json"]["correlation_cut"]
    assert cc["pairs_basis"] is None and cc["pairs_error"] == "RuntimeError"
    assert all(cc[k] is None for k in NEW_KEYS[1:-1])
    assert len(NEW_KEYS[1:-1]) == 7


def test_the_crew_keys_never_raise():
    class Bad(dict):
        def get(self, k, d=None):
            raise KeyError(k)
    out = crew._correlation_pairs_keys(Bad())
    assert out["pairs_basis"] is None and out["pairs_error"] == "KeyError"


def test_an_unreadable_switch_adds_nothing():
    import sys
    with patch.dict(sys.modules, {"config": None}):
        assert crew._correlation_pairs_keys({"pairs": {"pairs_checked": 1}}) == {}


def test_off_adds_nothing(monkeypatch):
    monkeypatch.setattr(config, "CORRELATION_PAIRS_RECORD_ENABLED", False)
    assert crew._correlation_pairs_keys({"pairs": {"pairs_checked": 1}}) == {}
    out, _ = _check("SNDK", _bulk(SNDK), HELD, on=False)
    assert "pairs" not in out


# --- config, registry, readers --------------------------------------------------

def test_the_switch_is_on_and_not_from_env():
    src = (ROOT / "config.py").read_text()
    assert "\nCORRELATION_PAIRS_RECORD_ENABLED = True\n" in src
    assert 'getenv("CORRELATION_PAIRS_RECORD_ENABLED"' not in src
    from agents import analyst
    assert "CORRELATION_PAIRS_RECORD_ENABLED" not in analyst._config_env_record().get("env_set", ())


def test_the_registry_stage():
    import importlib.util
    spec = importlib.util.spec_from_file_location("src", ROOT / "scripts" / "shadow_registry_check.py")
    src = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(src)
    st = next(s for s in src.STAGES if s["stage"] == "correlation_pairs")
    assert st["switch"] == "CORRELATION_PAIRS_RECORD_ENABLED" and st["expect_rows"] == "conditional"
    assert st["trigger"] == src._BUY_APPROVALS
    assert st["sources"] == ((src._APR, "risk_json->'correlation_cut' ? 'pairs_basis'"),)


def test_nothing_reads_the_new_keys():
    """Tripwire: whoever adds a reader (a readout, a sizing use) updates this."""
    allowed = {"risk_manager.py", "agents/crew.py", "config.py", "scripts/shadow_registry_check.py"}
    files = [p for p in ROOT.glob("*.py")] + list((ROOT / "agents").rglob("*.py")) + \
        list((ROOT / "scripts").rglob("*.py"))
    found = set()
    for p in files:
        text = p.read_text(errors="ignore")
        if any(k in text for k in ("pairs_skipped", "skipped_with", "pairs_basis")):
            found.add(str(p.relative_to(ROOT)))
    assert found <= allowed and {"risk_manager.py", "agents/crew.py"} <= found
    # No comparison on the record's values in either file.
    for f in ("risk_manager.py", "agents/crew.py"):
        tree = ast.parse((ROOT / f).read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Compare):
                text = ast.unparse(node)
                assert "pairs_skipped" not in text and "skip_reasons" not in text, text
