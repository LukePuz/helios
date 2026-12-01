import importlib.util
import os
import sys
from datetime import date, datetime
from zoneinfo import ZoneInfo

_spec = importlib.util.spec_from_file_location(
    "plan_thesis_test_readout",
    os.path.join(os.path.dirname(__file__), "..", "scripts", "plan_thesis_test_readout.py"))
r = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(r)

NY = ZoneInfo("America/New_York")
NOW = datetime(2026, 12, 1, 9, 0, tzinfo=NY)
PLANS = [
    {"id": 63, "ticker": "NVDA", "source": "verdict", "revision": 2,
     "created_at": None, "catalyst_date": date(2026, 11, 30)},
    {"id": 70, "ticker": "ANET", "source": "held_seed", "revision": 0,
     "created_at": None, "catalyst_date": date(2027, 2, 9)},
    {"id": 71, "ticker": "IONQ", "source": "verdict", "revision": 0,
     "created_at": None, "catalyst_date": None},
]
CREATORS = [
    ("63", "REVISE", "Guidance beats and $212 holds", "+8 to +12%", "-6% on a miss"),
    ("63", "REVISE", "a later duplicate", None, None),
    ("70", "SEEDED", None, None, None),
]


def test_clean_masks_dollars_and_cuts():
    assert r.clean("holds $1,234.50 and $ 99") == "holds $[x] and $[x]"
    assert r.clean(None) == "-" and r.clean("   ") == "-"
    assert r.clean("a|b") == "a/b"
    long = r.clean("x" * 500)
    assert len(long) == r.TEXT_MAX and long.endswith("…")


def test_build_links_the_first_creator_and_flags_passed_catalysts():
    recs = {x["plan_id"]: x for x in r.build(PLANS, CREATORS, date(2026, 12, 1))}
    assert recs[63]["creator"] == "REVISE"
    assert recs[63]["upside_exists_if"] == "Guidance beats and $212 holds"
    assert recs[63]["catalyst_passed"] is True
    assert recs[70]["creator"] == "SEEDED" and recs[70]["catalyst_passed"] is False
    assert recs[71]["creator"] is None and recs[71]["catalyst_passed"] is False


def test_render_lists_passed_plans_without_prices():
    recs = r.build(PLANS, CREATORS, NOW.date())
    text = r.render(recs, [("absent", 40, 0), ("false", 300, 3)], date(2026, 11, 1),
                    "live", "h", NOW)
    assert "Generated 2026-12-01 09:00 ET at h." in text
    assert "- Plans: 3; with their creating verdict found: 2; of those with a thesis test" \
           " (upside_exists_if): 1" in text
    assert "| 63 | NVDA | 2026-11-30 | - | REVISE | Guidance beats and $[x] holds |" in text
    assert "$212" not in text
    assert "| false | 300 | 3 |" in text
    assert "ANET" not in text.split("## Model outputs")[0].split("## Plans whose")[1]


def test_render_with_no_passed_catalysts():
    text = r.render(r.build(PLANS[1:], [], NOW.date()), [], date(2026, 11, 1), "live", "h", NOW)
    assert "## Plans whose catalyst date has passed\n\nNone." in text


def test_main_refuses_without_the_pooler_port(monkeypatch, capsys):
    monkeypatch.setenv("SUPABASE_PORT", "5432")
    monkeypatch.setitem(sys.modules, "db", None)
    assert r.main([]) == 2
    assert "6543" in capsys.readouterr().err


def test_own_earnings_flag_and_range_pairs():
    earnings = {("NVDA", date(2026, 11, 19)), ("ANET", date(2027, 2, 9))}
    recs = {x["plan_id"]: x for x in r.build(PLANS, CREATORS, NOW.date(), earnings)}
    assert recs[63]["own_earnings"] is False
    assert recs[70]["own_earnings"] is True
    assert recs[71]["own_earnings"] is None          # no catalyst date
    on = r.build(PLANS[:1], CREATORS, NOW.date(), {("NVDA", date(2026, 11, 30))})
    text = r.render(on, [], date(2026, 11, 1), "live", "h", NOW)
    assert "of those dated to the ticker's own stored earnings date: 1" in text
    assert "| 63 | NVDA | 2026-11-30 | yes | REVISE |" in text
    assert "| +8 to +12% | -6% on a miss | 1 |" in text
