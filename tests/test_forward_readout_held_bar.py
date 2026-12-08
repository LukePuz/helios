"""scripts/forward_readout.py held_bar_label / held_bar_groups (audit
2026-12-07 19:23 #1): held HOLDs at c5+ split by stated UDR against the buy
bar. No DB."""
import importlib.util
import os
from datetime import date, datetime, timedelta, timezone

_P = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "scripts", "forward_readout.py")
_spec = importlib.util.spec_from_file_location("forward_readout_held_bar", _P)
F = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(F)

HELD = {"held_review": True, "final_conviction": 6}


def test_label_splits_on_the_bar_and_skips_other_rows():
    assert F.held_bar_label("HOLD", {**HELD, "udr": "1.3"}, 2.0) == "held HOLD c5+, UDR < 2"
    assert F.held_bar_label("HOLD", {**HELD, "udr": 2.0}, 2.0) == "held HOLD c5+, UDR >= 2"
    assert F.held_bar_label("HOLD", {**HELD, "udr": None}, 2.0) == "held HOLD c5+, UDR not stated"
    assert F.held_bar_label("HOLD", {**HELD, "udr": "nan"}, 2.0) == "held HOLD c5+, UDR not stated"
    assert F.held_bar_label("TRIM", {**HELD, "udr": "1.0"}, 2.0) is None
    assert F.held_bar_label("HOLD", {"final_conviction": 6, "udr": "1.0"}, 2.0) is None   # not held
    assert F.held_bar_label("HOLD", {**HELD, "final_conviction": 3, "udr": "1.0"}, 2.0) is None


def test_groups_give_forward_rows_per_side():
    days, d = [], date(2026, 11, 2)
    while len(days) < 30:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    bars = {t: [(dd, 100.0 + i) for i, dd in enumerate(days)] for t in ("SPY", "IONQ", "NVDA")}
    ts = datetime(2026, 11, 3, 16, 0, tzinfo=timezone.utc)
    rows = [("IONQ", "HOLD", ts, {**HELD, "udr": "1.3"}),
            ("NVDA", "HOLD", ts, {**HELD, "udr": "4.8"}),
            ("NVDA", "EXIT", ts, {**HELD, "udr": "0.5"})]
    g = F.held_bar_groups(rows, bars, 2.0)
    assert set(g) == {"held HOLD c5+, UDR < 2", "held HOLD c5+, UDR >= 2"}
    assert [r["symbol"] for r in g["held HOLD c5+, UDR < 2"]] == ["IONQ"]
    text = F.readout(g, date(2026, 11, 2), "live", "x")
    assert "| held HOLD c5+, UDR < 2 " in text and "$" not in text
