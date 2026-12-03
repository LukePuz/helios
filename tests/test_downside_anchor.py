"""Record-only downside anchoring (agents/downside_anchor.py; audit
2026-11-26-1253 #1, batch-1135 row 12) on signals.decision.downside_anchor:
expected_downside_pct against the brief's Support rungs, protective stop and
52-week low, parsed from the prompt sent, at target_anchor's 0.5% tolerance,
and the target/downside anchor pair. Nothing in the prompt, brief, gates,
sizing or routing reads it. No broker, DB or LLM."""
import inspect
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

import config
import test_target_anchor as _ta
from agents import analyst
from agents import downside_anchor as da
from agents import target_anchor as ta

PRICE = 180.0
RUNGS = [{"price": 140.0, "types": ["ma200"]}, {"price": 148.86, "types": ["swing_low"]},
         {"price": 190.0, "types": ["swing_high"]}]
LADDER = {**_ta.LADDER, "street_consensus_target": 204.0, "rungs": RUNGS}
STOP = {"entry_price": 170.0, "stop_price": 135.18}


def _structure(ladder=LADDER):
    import context_engine
    with patch.object(config, "BRIEF_PRICE_STRUCTURE", True), \
         patch("agents.price_action.compute_price_action", return_value=None), \
         patch("agents.price_action.compute_trend_template", return_value=None), \
         patch("agents.chase_risk.compute_chase_risk", return_value=None), \
         patch("db.get_trade_ladder", return_value=ladder):
        return context_engine._price_structure_section("NVDA", PRICE)


def _position(stop=STOP):
    import context_engine
    with patch.object(config, "BRIEF_POSITION_CONTEXT", True), \
         patch("db.get_position_stop", return_value=stop), \
         patch("db.get_position_context", return_value={}), \
         patch("agents.price_action.compute_price_action", return_value=None), \
         patch("agents.price_action.compute_trend_template", return_value=None), \
         patch("context_engine._note_position_context"):
        return context_engine._position_context_section("NVDA", PRICE)


def _history(low=120.0, n=260):
    import context_engine
    bars = [{"date": f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}", "close": 170.0, "high": 175.0,
             "low": 165.0, "volume": 100} for i in range(n)]
    bars[5]["low"] = low
    with patch.object(config, "BRIEF_PRICE_HISTORY", True), \
         patch("db.get_price_history", return_value=bars):
        return context_engine._price_history_section("NVDA", PRICE)


def _prompt(structure=True, position=True, history=True, price=PRICE):
    parts = [f"Current Price: ${price:.2f}" if price else "Current Price: UNKNOWN"]
    if structure:
        parts.append(_structure())
    if position:
        parts.append(_position())
    if history:
        parts.append(_history())
    return "\n".join(parts)


PARSED = {"valuation": {"bull_case_target": "$204"}}


def _rec(downside, prompt=None, parsed=PARSED):
    return da.downside_anchor_record({"expected_downside_pct": downside}, parsed,
                                     _prompt() if prompt is None else prompt)


# --- the brief's lines, as context_engine prints them --------------------------

def test_the_lines_are_read_from_the_real_sections():
    lines = da.brief_downside_lines(_prompt())
    assert lines["price"] == 180.0 and lines["price_lines"] == 1 and lines["support_lines"] == 1
    got = lines["lines"]
    assert got["support_1"] == {"level": 148.86, "detail": "swing_low"}    # nearest first
    assert got["support_2"] == {"level": 140.0, "detail": "ma200"}
    assert got["stop"] == {"level": 135.18}
    assert got["low_52w"] == {"level": 120.0, "span": "52-week", "date": "2026-01-06"}


def test_a_short_cache_names_its_session_span():
    lines = da.brief_downside_lines("Current Price: $180.00\n" + _history(n=120))
    assert lines["lines"]["low_52w"]["span"] == "120-session"


def test_absent_lines_are_none():
    lines = da.brief_downside_lines(_prompt(position=False, history=False))
    assert lines["lines"]["stop"] is None and lines["lines"]["low_52w"] is None
    assert lines["lines"]["support_1"]["level"] == 148.86
    empty = da.brief_downside_lines("")
    assert empty["price"] is None and set(empty["lines"].values()) == {None}


# --- the comparison -------------------------------------------------------------

def test_the_support_copy_is_matched():
    r = _rec(-17.3)
    assert r["implied_level"] == 148.86 and r["matched"] == ["support_1"]
    assert r["downside_side"] == "support" and r["target_side"] == "street"
    assert r["anchor_pair"] == "street+support"
    s1 = r["lines"]["support_1"]
    assert s1["pct_vs_price"] == -17.3 and s1["diff_pp"] == 0.0 and s1["equals"] is True
    assert r["lines"]["stop"]["equals"] is False and r["lines"]["stop"]["pct_vs_price"] == -24.9
    assert r["equals_tol"] == ta.TARGET_EQUALS_TOL == 0.005 and r["missing"] == {}


def test_the_stop_copy_is_matched():
    r = _rec(-24.9)
    assert r["matched"] == ["stop"] and r["anchor_pair"] == "street+stop"


def test_the_tolerance_is_target_anchors_on_the_level():
    assert _rec(-17.0)["lines"]["support_1"]["equals"] is True     # 149.40 / 148.86: 0.36%
    r = _rec(-16.8)                                                # 149.76 / 148.86: 0.60%
    assert r["lines"]["support_1"]["equals"] is False and r["matched"] == []
    assert r["lines"]["support_1"]["diff_pp"] == 0.5
    with patch.object(ta, "TARGET_EQUALS_TOL", 0.01):
        assert _rec(-16.8)["matched"] == ["support_1"]


def test_no_match_is_none_and_the_pair_says_so():
    r = _rec(-31.6)
    assert r["matched"] == [] and r["downside_side"] == "none"
    assert r["anchor_pair"] == "street+none"


def test_two_lines_at_one_level_both_match():
    """The audit: the Support rung is often the 52-week / swing low itself."""
    ladder = {**LADDER, "rungs": [{"price": 120.0, "types": ["low_52w"]}]}
    prompt = "Current Price: $180.00\n" + _structure(ladder) + "\n" + _history(low=120.0)
    r = _rec(round((120.0 / 180.0 - 1) * 100, 2), prompt=prompt)
    assert r["matched"] == ["support_1", "low_52w"]
    assert r["downside_side"] == "support+low_52w"
    assert r["anchor_pair"] == "street+support+low_52w"


@pytest.mark.parametrize("value", [None, True, "-17.3", float("nan"), float("inf"), [], {}])
def test_an_unusable_downside_is_unknown(value):
    r = _rec(value)
    assert r["downside_pct"] is None and r["implied_level"] is None
    assert r["matched"] is None and r["downside_side"] is None and r["anchor_pair"] is None
    assert r["missing"]["downside_pct"] == "unparsed"
    assert r["lines"]["support_1"]["equals"] is None and r["lines"]["support_1"]["diff_pp"] is None
    assert r["lines"]["support_1"]["pct_vs_price"] == -17.3       # the raw line is still there
    assert r["target_side"] == "street"


def test_no_price_is_unknown():
    r = _rec(-17.3, prompt=_prompt(price=None))
    assert r["price"] is None and r["implied_level"] is None and r["matched"] is None
    assert r["missing"]["price"] == "no Current Price line in the prompt"
    assert r["lines"]["support_1"]["pct_vs_price"] is None


def test_the_sign_is_recorded_as_written():
    assert _rec(-17.3)["downside_sign"] == "negative"
    r = _rec(17.3)
    assert r["downside_sign"] == "positive" and r["matched"] == []
    assert _rec(0)["downside_sign"] == "zero"
    assert _rec(None)["downside_sign"] is None


def test_an_integer_downside_counts():
    ladder = {**LADDER, "rungs": [{"price": 144.0, "types": ["ma50"]}]}
    r = _rec(-20, prompt="Current Price: $180.00\n" + _structure(ladder))
    assert r["downside_pct"] == -20.0 and r["matched"] == ["support_1"]


# --- the target side ---------------------------------------------------------

@pytest.mark.parametrize("bull, side", [("$204", "street"), ("$150", "fv"), ("$170", "none"),
                                        ("no figure", None)])
def test_the_target_side(bull, side):
    r = _rec(-17.3, parsed={"valuation": {"bull_case_target": bull}})
    assert r["target_side"] == side
    assert r["anchor_pair"] == (f"{side}+support" if side else None)


def test_street_and_fair_value_equal_both_count():
    ladder = {**LADDER, "fair_value_blended": 204.0}
    r = _rec(-17.3, prompt="Current Price: $180.00\n" + _structure(ladder))
    assert r["target_side"] == "street+fv" and r["anchor_pair"] == "street+fv+support"


def test_the_target_side_is_target_anchors_own_reading():
    prompt = _prompt()
    for bull in ("$204", "$150", "$170", "x"):
        parsed = {"valuation": {"bull_case_target": bull}}
        t = ta.targets_record(parsed, prompt)
        r = da.downside_anchor_record({"expected_downside_pct": -17.3}, parsed, prompt)
        assert (r["target_equals_street"], r["target_equals_fv"]) == \
               (t["target_equals_street"], t["target_equals_fv"])


def test_no_fair_value_line_leaves_the_pair_unknown():
    r = _rec(-17.3, prompt="Current Price: $180.00\nSupport: $148.86 (swing_low)")
    assert r["matched"] == ["support_1"] and r["target_side"] is None and r["anchor_pair"] is None


def test_the_downside_comes_from_model_output_not_parsed():
    r = da.downside_anchor_record({"expected_downside_pct": -17.3},
                                  {**PARSED, "expected_downside_pct": -24.9}, _prompt())
    assert r["matched"] == ["support_1"]


# --- the switch and failure ---------------------------------------------------

@pytest.mark.switches(DOWNSIDE_ANCHOR_RECORD_ENABLED=False)
def test_switch_off():
    assert da.downside_anchor_record({"expected_downside_pct": -17.3}, PARSED, _prompt()) == \
           {"enabled": False}


@pytest.mark.parametrize("model_output, parsed, prompt", [
    (None, None, None), ("x", 5, 7), ({}, {}, ""), ({"expected_downside_pct": -17.3}, None, None)])
def test_never_raises_on_odd_inputs(model_output, parsed, prompt):
    r = da.downside_anchor_record(model_output, parsed, prompt)
    assert "error" not in r and r["anchor_pair"] is None


def test_an_internal_error_is_recorded():
    with patch("agents.downside_anchor.brief_downside_lines", side_effect=RuntimeError("x")):
        assert da.downside_anchor_record({}, {}, "") == {"error": "RuntimeError"}


def test_it_is_pure():
    with patch("db._get_conn") as get:
        _rec(-17.3)
    assert not get.called
    src = inspect.getsource(da)
    assert "import db" not in src and "_get_conn" not in src


# --- analyst integration ---------------------------------------------------------

def test_on_the_verdicts_decision_from_the_prompt_sent():
    spy = MagicMock(wraps=da.downside_anchor_record)
    with patch("agents.downside_anchor.downside_anchor_record", spy):
        result, decision, sent = _ta._analyze(ladder=LADDER)
    assert spy.call_count == 1
    mo, parsed, prompt = spy.call_args.args
    assert prompt == sent.args[0]                        # the exact prompt _call_ollama got
    assert mo == decision["model_output"]
    rec = decision["downside_anchor"]
    # db.get_trade_ladder is patched to None for the call, so the rungs can
    # only come from the brief text in the prompt.
    assert rec["lines"]["support_1"]["level"] == 148.86 and rec["price"] == 180.0
    # the fixture's reply has no expected_downside_pct
    assert rec["downside_pct"] is None and rec["anchor_pair"] is None
    assert rec["target_side"] == "street"                # $204 against the street $204
    assert "downside_anchor" not in result


def test_a_failing_record_changes_nothing_else():
    result, decision, sent = _ta._analyze(ladder=LADDER)
    with patch("agents.downside_anchor.downside_anchor_record",
               MagicMock(side_effect=RuntimeError("x"))):
        off, decision_off, sent_off = _ta._analyze(ladder=LADDER)
    assert decision_off["downside_anchor"] == {"error": "RuntimeError"}
    assert sent == sent_off
    for r in (result, off):
        r.pop("timestamp")
    assert _ta._without_clock(result) == _ta._without_clock(off)
    skip = {"downside_anchor", "catalyst_check"}
    assert {k: v for k, v in decision.items() if k not in skip} == \
           {k: v for k, v in decision_off.items() if k not in skip}


def test_the_switch_off_changes_nothing_else():
    result, decision, sent = _ta._analyze(ladder=LADDER)
    with patch.object(config, "DOWNSIDE_ANCHOR_RECORD_ENABLED", False):
        off, decision_off, sent_off = _ta._analyze(ladder=LADDER)
    assert decision_off["downside_anchor"] == {"enabled": False}
    assert sent == sent_off
    for r in (result, off):
        r.pop("timestamp")
    assert _ta._without_clock(result) == _ta._without_clock(off)


def test_not_in_the_prompt_or_brief_path():
    for f in (analyst._build_prompt, analyst._prompt_template_full_text):
        assert "downside_anchor" not in inspect.getsource(f)
    import context_engine
    import knowledge_loader
    for m in (context_engine, knowledge_loader):
        assert "downside_anchor" not in inspect.getsource(m)
    assert "agents.downside_anchor" not in analyst._BRIEF_MODULES


def test_nothing_reads_it():
    import pathlib
    root = pathlib.Path(da.__file__).resolve().parent.parent
    hits = []
    for p in list(root.glob("*.py")) + list(root.glob("agents/*.py")) \
            + list(root.glob("ingestion/*.py")) + list(root.glob("scripts/*.py")):
        s = p.read_text(errors="ignore")
        if "downside_anchor" in s or "anchor_pair" in s:
            hits.append(p.relative_to(root).as_posix())
    assert sorted(hits) == ["agents/analyst.py", "agents/downside_anchor.py", "config.py",
                            "scripts/anchor_readout.py",   # offline readout (read-only)
                            "scripts/shadow_registry_check.py"]
