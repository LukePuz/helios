"""study_hold.py: decisions made on or after config.OUTCOME_HOLD_FROM are not
compared with later prices by any readout or nightly record. Synthetic data
only; no DB, broker or Redis."""
import glob
import importlib.util
import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

import config
import study_hold
from agents import crew

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
NY = ZoneInfo("America/New_York")
LAST = datetime(2026, 12, 31, 23, 59, tzinfo=NY)
FIRST = datetime(2027, 1, 1, 0, 0, tzinfo=NY)
_REAL_UVF_EDIT = crew._unrouted_forward_book_edit   # conftest stubs both per test
_REAL_RECLAIM_EDIT = crew._reclaim_book_edit


def _script(name):
    spec = importlib.util.spec_from_file_location(f"_hold_{name}", os.path.join(ROOT, "scripts", f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_shipped_setting_is_the_start_of_2027():
    with open(os.path.join(ROOT, "config.py")) as f:
        assert re.search(r'^OUTCOME_HOLD_FROM = "2027-01-01"$', f.read(), re.M)


def test_the_new_york_date_decides():
    assert study_hold.held_back(LAST) is False
    assert study_hold.held_back(FIRST) is True
    # 2027 in UTC, still December 31 in New York; a naive time reads as UTC.
    assert study_hold.held_back(datetime(2027, 1, 1, 4, 59, tzinfo=timezone.utc)) is False
    assert study_hold.held_back(datetime(2027, 1, 1, 4, 59)) is False
    assert study_hold.held_back(datetime(2027, 1, 1, 5, 0)) is True
    assert study_hold.held_back(date(2026, 12, 31)) is False and study_hold.held_back(date(2027, 1, 1))
    assert study_hold.held_back("2026-12-31") is False and study_hold.held_back("2027-01-01")
    assert study_hold.held_back(LAST.isoformat()) is False and study_hold.held_back(FIRST.isoformat())
    assert study_hold.held_back("2027-01-01T04:59:00Z") is False


@pytest.mark.parametrize("bad", [None, "", "soon", 5])
def test_an_unreadable_time_is_held_back(bad):
    assert study_hold.held_back(bad) is True


def test_none_turns_it_off_and_a_bad_setting_does_not(monkeypatch):
    monkeypatch.setattr(config, "OUTCOME_HOLD_FROM", None)
    assert study_hold.hold_from() is None and study_hold.held_back(FIRST) is False
    monkeypatch.setattr(config, "OUTCOME_HOLD_FROM", "next year")
    assert study_hold.hold_from() == date(2027, 1, 1)
    monkeypatch.delattr(config, "OUTCOME_HOLD_FROM")
    assert study_hold.hold_from() == date(2027, 1, 1)


def _bars(first=date(2026, 12, 21), n=40):
    days = [first + timedelta(days=i) for i in range(n) if (first + timedelta(days=i)).weekday() < 5]
    return {t: [(d, 100.0 + i * k) for i, d in enumerate(days)] for t, k in (("SPY", 0), ("NVDA", 1))}


def test_forward_readout_leaves_study_decisions_out_and_says_so(monkeypatch):
    fr = _script("forward_readout")
    f = {"final_conviction": 7}
    rows = [("NVDA", "OPEN", datetime(2026, 12, 30, 15, tzinfo=timezone.utc), f),
            ("NVDA", "OPEN", datetime(2027, 1, 4, 15, tzinfo=timezone.utc), f),
            ("NVDA", "ADD", datetime(2027, 1, 5, 15, tzinfo=timezone.utc), f)]
    groups = fr.collect(rows, _bars())
    assert [len(v) for v in groups.values()] == [1] and groups.held_back == 2
    text = fr.readout(groups, date(2026, 12, 1), "live", "abc")
    assert "Not scored: 2 decision(s) made on or after 2027-01-01" in text
    conv = fr.conviction_readout(rows, _bars(), date(2026, 12, 1), "live", "abc")
    assert "| c7 | 5 | 1 | 0 |" in conv and "Not scored: 2 decision(s)" in conv
    assert "Not scored" not in fr.readout(fr.collect(rows[:1], _bars()), date(2026, 12, 1), "live", "abc")
    monkeypatch.setattr(config, "OUTCOME_HOLD_FROM", None)
    off = fr.collect(rows, _bars())
    assert sum(len(v) for v in off.values()) == 3 and off.held_back == 0


def test_plan_readouts_leave_study_plans_out():
    pf = _script("plan_forward_readout")
    plans = [{"ticker": "NVDA", "created_at": t} for t in (LAST, FIRST)]
    with patch.object(pf, "analyse_plan", side_effect=lambda p, b: {"plan": p}) as scored, \
         patch.object(pf, "readout", side_effect=lambda recs, *a: f"{len(recs)} plans\n"):
        out = pf.build(plans, {}, date(2026, 12, 1), "live", "abc", FIRST)
    assert scored.call_count == 1 and out.startswith("1 plans") and "Not scored: 1 decision(s)" in out
    pl = _script("plan_level_readout")
    with patch.object(pl, "analyse", return_value=[]) as an, patch.object(pl, "in_force", return_value=[]), \
         patch.object(pl, "in_force_summary", return_value={}), patch.object(pl, "forward_rows", return_value=[]), \
         patch.object(pl, "readout", return_value="levels\n"):
        out = pl.build([dict(p, levels_source="x") for p in plans], [], {}, date(2026, 12, 1), "live", "abc", FIRST)
    assert [p["created_at"] for p in an.call_args[0][0]] == [LAST] and "Not scored: 1 decision(s)" in out


@pytest.mark.parametrize("now,kept", [(LAST, True), (FIRST, False)])
def test_live_records_stop_with_the_first_study_decision(monkeypatch, now, kept):
    monkeypatch.setattr(config, "UNROUTED_VERDICT_FORWARD_SHADOW_ENABLED", True)
    monkeypatch.setattr(config, "ENTRY_GATE_RECLAIM_SHADOW_ENABLED", True)
    monkeypatch.setattr(crew, "_unrouted_forward_book_edit", _REAL_UVF_EDIT)
    monkeypatch.setattr(crew, "_reclaim_book_edit", _REAL_RECLAIM_EDIT)
    st = {}
    verdict = {"ticker": "NVDA", "action": "WATCH", "conviction": 6, "provenance": {"signal_id": 1}}
    with patch("db.get_state_strict", side_effect=lambda k, d=None: st.get(k, d)), \
         patch("db.set_state", side_effect=lambda k, v: st.__setitem__(k, v)), \
         patch("stop_lock._redis", side_effect=RuntimeError("no redis")):
        assert crew._unrouted_verdict_forward_record(verdict, now=now) is kept
        assert crew._entry_gate_reclaim_record("NVDA", dict(verdict, action="ADD"),
                                               {"trend": {"blocked": True}}, None, now=now) is kept
    assert sum(bool(json.loads(v)) for v in st.values()) == (2 if kept else 0)


def test_c6_outcomes_skip_study_verdicts():
    import tasks
    rows = [{"shadow_key": k, "as_of": t.isoformat(), "ticker": k} for k, t in (("OLD", LAST), ("NEW", FIRST))]
    with patch("db.get_activity_rows", return_value=rows), \
         patch("db.get_activity_shadow_keys", return_value=set()), \
         patch("stop_lock._redis", side_effect=RuntimeError("no redis")), \
         patch("db.log_activity", return_value=True), \
         patch("db.get_price_history_bulk", return_value={}) as bars:
        tasks._check_c6_bar_outcomes(today=date(2027, 1, 20))
    assert bars.call_args[0][0] == ["OLD"]
    with patch("db.get_activity_rows", return_value=rows[1:]), \
         patch("db.get_price_history_bulk") as bars:
        assert tasks._check_c6_bar_outcomes(today=date(2027, 1, 20)) == 0
    bars.assert_not_called()


# Scripts that read both saved decisions and daily prices without the hold.
_NOT_SCORING = {
    "batch_verify.py": "checks that rows exist",
    "big_move_coverage.py": "same-day coverage of moves that already happened",
    "book_readout.py": "the simulated portfolios' returns, which the owner analyses",
    "book_rebalance_readout.py": "the simulated portfolios' returns, which the owner analyses",
    "compile_plan_readout.py": "the account's own closed lots",
}


def test_every_script_that_scores_decisions_asks_the_hold():
    """A new script that joins decisions to prices must use study_hold (or
    forward_readout.collect, which does), or be listed above with its reason."""
    missing = []
    for path in glob.glob(os.path.join(ROOT, "scripts", "*.py")):
        with open(path) as f:
            src = f.read()
        if re.search(r"FROM price_history", src) and \
                re.search(r"FROM (signals|trade_plans|activity_feed)\b", src) and \
                "study_hold" not in src and ".collect(" not in src and \
                os.path.basename(path) not in _NOT_SCORING:
            missing.append(os.path.basename(path))
    assert missing == []
