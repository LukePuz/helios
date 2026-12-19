"""books.planner and tasks._log_book_plans (record only)."""

from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from books import planner, scoring

NOW = datetime(2026, 12, 21, 22, 30, tzinfo=timezone.utc)      # Mon 17:30 ET


def _v(conv, subs=(4, 5, 3, 5), up=20.0, down=-10.0, age=1):
    mo = {"conviction": conv, "expected_return_pct": up, "expected_downside_pct": down}
    mo.update(dict(zip(scoring.SUBSCORES, subs)))
    return {"conviction": conv, "model_output": mo, "timestamp": NOW - timedelta(days=age)}


def _bars(price, n=140, drift=0.001):
    out, p = [], price
    for i in range(n):
        p *= 1 + drift * (1 if i % 3 else -1.5)
        out.append({"date": f"2026-{(i // 28) % 12 + 1:02d}-{i % 28 + 1:02d}", "close": p})
    return out


VERDICTS = {"NVDA": _v(7), "AMD": _v(5), "MU": _v(6), "MSFT": _v(6, subs=(5, 5, 4, 5)),
            "NOW": _v(6, subs=(3, 3, 3, 3)), "OLD": _v(7, age=30), "DRAM": _v(7)}
GROUPS = {"gics": {"NVDA": "Semis", "AMD": "Semis", "MU": "Semis", "MSFT": "Soft", "NOW": "Soft"},
          "yahoo": {"NVDA": "Semiconductors", "AMD": "Semiconductors", "MU": "Semiconductors",
                    "MSFT": "Software", "NOW": "Software"}}
BARS = {t: _bars(p) for t, p in [("NVDA", 180), ("AMD", 120), ("MU", 90), ("MSFT", 480),
                                  ("NOW", 900), ("XLK", 165), ("OLD", 50), ("DRAM", 30)]}


def test_build_records_covers_every_book_scorer_grouping_and_size():
    recs = planner.build_records(VERDICTS, GROUPS, BARS, 1800.0, now=NOW, exclude={"DRAM"})
    assert len(recs) == len(scoring.SCORERS) * (1 + len(GROUPS) * 4)
    for r in recs:
        assert set(r["sizes"]) == {"live", "2k", "5k", "25k", "100k"}
    books = {(r["book"], r["grouping"]) for r in recs}
    assert ("portfolio", None) in books and ("pairs_beta", "gics") in books
    assert ("rank_ls_dollar", "yahoo") in books


def test_stale_and_excluded_names_never_planned():
    recs = planner.build_records(VERDICTS, GROUPS, BARS, 1800.0, now=NOW, exclude={"DRAM"})
    held = {h["ticker"] for r in recs for p in r["sizes"].values() for h in p["holdings"]}
    assert "OLD" not in held and "DRAM" not in held


def test_small_account_marks_shorts_not_allowed_and_large_allows():
    recs = planner.build_records(VERDICTS, GROUPS, BARS, 1800.0, now=NOW)
    pr = next(r for r in recs if r["book"] == "pairs_dollar" and r["grouping"] == "gics"
              and r["scorer"] == "conviction")
    assert pr["sizes"]["live"]["short_allowed"] is False
    assert pr["sizes"]["25k"]["short_allowed"] is True
    assert pr["sizes"]["25k"]["n_short"] >= 1


def test_no_live_size_when_nav_unknown():
    recs = planner.build_records(VERDICTS, GROUPS, BARS, None, now=NOW)
    assert all("live" not in r["sizes"] for r in recs)


def test_records_carry_no_dollar_amounts():
    recs = planner.build_records(VERDICTS, GROUPS, BARS, 1800.0, now=NOW)
    text = repr(recs)
    assert "1800" not in text and "nav" not in text


# ---------------------------------------------------------------- task hook

@pytest.mark.switches(BOOK_PLAN_RECORD_ENABLED=True)
def test_log_book_plans_writes_once_per_key():
    import tasks
    written = []
    with patch("db.get_activity_shadow_keys", return_value=set()), \
         patch("db.get_latest_verdicts", return_value=VERDICTS), \
         patch("db.get_industry_beta_bulk",
               return_value={t: {"industry": g, "sector": None, "beta": None}
                             for t, g in GROUPS["yahoo"].items()}), \
         patch("db.get_price_history_bulk", return_value=BARS), \
         patch("db.get_portfolio_history", return_value=[{"total_value": 1800.0}]), \
         patch("ingestion.sp500_universe.get_sp500_constituents",
               return_value={t: {"gics_sub_industry": g} for t, g in GROUPS["gics"].items()}), \
         patch("knowledge_loader.get_all_tickers", return_value=sorted(VERDICTS)), \
         patch("knowledge_loader.get_etf_tickers", return_value={"DRAM"}), \
         patch("db.log_activity", side_effect=lambda *a, **k: written.append(a) or True):
        n = tasks._log_book_plans(now=NOW)
    assert n == len(written) == len(scoring.SCORERS) * 9
    stage, ticker, msg, sent, extra = written[0]
    assert stage == "book_plan" and ticker == ""
    assert extra["shadow_key"].startswith("live:2026-12-21:") or extra["shadow_key"].count(":") == 4
    assert extra["snapshot_date"] == "2026-12-21"
    keys = {w[4]["shadow_key"] for w in written}
    with patch("db.get_activity_shadow_keys", return_value=keys), \
         patch("db.get_latest_verdicts", return_value=VERDICTS), \
         patch("db.get_industry_beta_bulk", return_value={}), \
         patch("db.get_price_history_bulk", return_value=BARS), \
         patch("db.get_portfolio_history", return_value=[]), \
         patch("ingestion.sp500_universe.get_sp500_constituents", return_value={}), \
         patch("knowledge_loader.get_all_tickers", return_value=sorted(VERDICTS)), \
         patch("knowledge_loader.get_etf_tickers", return_value=set()), \
         patch("db.log_activity") as la:
        tasks._log_book_plans(now=NOW)
    assert not any(c.args[4]["shadow_key"] in keys for c in la.call_args_list)


@pytest.mark.switches(BOOK_PLAN_RECORD_ENABLED=True)
def test_log_book_plans_skips_weekend_and_failed_reads():
    import tasks
    sat = datetime(2026, 12, 19, 22, 0, tzinfo=timezone.utc)
    with patch("db.log_activity") as la:
        assert tasks._log_book_plans(now=sat) == 0
    with patch("db.get_activity_shadow_keys", return_value=None), patch("db.log_activity") as la:
        assert tasks._log_book_plans(now=NOW) == 0
    la.assert_not_called()
    with patch("db.get_activity_shadow_keys", return_value=set()), \
         patch("db.get_latest_verdicts", return_value=None), \
         patch("db.get_industry_beta_bulk", return_value={}), \
         patch("knowledge_loader.get_all_tickers", return_value=["NVDA"]), \
         patch("knowledge_loader.get_etf_tickers", return_value=set()), \
         patch("db.log_activity") as la:
        assert tasks._log_book_plans(now=NOW) == 0
    la.assert_not_called()


def test_switch_off_writes_nothing(monkeypatch):
    import config
    import tasks
    monkeypatch.setattr(config, "BOOK_PLAN_RECORD_ENABLED", False)
    with patch("db.log_activity") as la, patch("db.get_activity_shadow_keys") as k:
        assert tasks._log_book_plans(now=NOW) == 0
    la.assert_not_called()
    k.assert_not_called()


def test_shipped_default_is_on():
    import importlib
    import config
    src = open(config.__file__).read()
    assert "\nBOOK_PLAN_RECORD_ENABLED = True\n" in src
