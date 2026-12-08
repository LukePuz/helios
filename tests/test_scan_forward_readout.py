"""scripts/scan_forward_readout.py: groups and sections (no DB)."""
import importlib.util
import os
from datetime import date, datetime, timedelta, timezone

_P = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "scripts", "scan_forward_readout.py")
_spec = importlib.util.spec_from_file_location("scan_forward_readout", _P)
R = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(R)

T0 = datetime(2026, 11, 2, 15, 0, tzinfo=timezone.utc)   # Mon 10:00 ET


def _bars():
    days, d = [], date(2026, 10, 26)
    while len(days) < 40:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    out = {}
    for t, step in (("SPY", 0.001), ("AAA", 0.01), ("BBB", -0.005), ("CCC", 0.0)):
        out[t] = [(dd, 100 * (1 + step) ** i) for i, dd in enumerate(days)]
    return out


def test_band_is_zero_padded_and_handles_missing():
    assert R.band(65) == "composite 060-069"
    assert R.band(100) == "composite 100-109"
    assert R.band(5.5) == "composite 000-009"
    assert R.band(None) == "composite not recorded" and R.band("x") == "composite not recorded"


def test_threshold_side_never_assumes_a_threshold():
    assert R.threshold_side(65, 65) == "at or above threshold"
    assert R.threshold_side(64, "65") == "below threshold"
    assert R.threshold_side(70, None) == "threshold not recorded"
    assert R.threshold_side(None, 65) == "composite not recorded"


def test_shortlist_label_uses_the_recorded_list_only():
    f = {"threshold": 40, "returned_tickers": ["AAA"]}
    assert R.shortlist_label("AAA", 70, f) == "returned"
    assert R.shortlist_label("BBB", 50, f) == "above threshold, not returned"
    assert R.shortlist_label("CCC", 30, f) == "below threshold"
    old = {"threshold": 40}
    assert R.shortlist_label("AAA", 70, old) == "at or above threshold (returned not recorded)"
    assert R.shortlist_label("AAA", 70, None) == "threshold not recorded"


def test_funnel_by_day_keeps_this_env_and_the_last_row():
    rows = [(T0, {"env": "paper", "threshold": 1}), (T0 + timedelta(hours=1), {"env": "live", "threshold": 2}),
            (T0 + timedelta(hours=2), {"threshold": 3, "env": "live"})]
    assert R._funnel_by_day(rows, "live") == {date(2026, 11, 2): {"threshold": 3, "env": "live"}}


def test_build_has_both_sections_and_the_definition_note():
    scans = [("AAA", T0, 75, "HIGH", "65"), ("BBB", T0, 30, "LOW", "65"),
             ("CCC", T0, 10, "PASS", None)]
    cands = [("AAA", T0, 70), ("BBB", T0, 45), ("CCC", T0, 20)]
    funnels = [(T0, {"env": "live", "threshold": 40, "returned_tickers": ["AAA"]})]
    text = R.build({"scans": scans, "candidates": cands, "funnels": funnels, "bars": _bars()},
                   date(2026, 10, 26), "live", "abc123",
                   now=datetime(2026, 12, 7, 19, 0, tzinfo=timezone.utc))
    assert "section failed" not in text
    for s in ("## Daily scan", "## Candidate scan", "### By priority", "### By composite band",
              "### By regime threshold side", "### By shortlist status"):
        assert s in text
    assert text.count(R.DEFINITION_NOTE) == 5
    for g in ("priority HIGH", "composite 070-079", "at or above threshold", "below threshold",
              "threshold not recorded", "returned", "above threshold, not returned"):
        assert f"| {g} " in text or f"| {g}|" in text, g
    assert "threshold recorded on 2" in text and "returned list on 1 of them" in text


def test_empty_inputs_say_so():
    text = R.build({}, date(2026, 10, 26), "live", "x")
    assert "No scanner_candidates rows" in text and "No watchlist_candidates rows" in text


def test_no_dollar_or_price_text():
    scans = [("AAA", T0, 75, "HIGH", "65")]
    text = R.build({"scans": scans, "bars": _bars()}, date(2026, 10, 26), "live", "x")
    assert "$" not in text
