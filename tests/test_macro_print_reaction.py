"""Macro print reaction, record only (audit 2026-12-04 03:23 #2, roadmap 04gx)."""
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd

from ingestion import macro_reaction as mr

ET = ZoneInfo("America/New_York")


def _bars(day, start_hm, closes):
    idx = pd.date_range(datetime(*day, *start_hm, tzinfo=ET), periods=len(closes), freq="1min")
    return pd.DataFrame({"Close": closes}, index=idx)


JOBS = (2026, 12, 4)
FOMC = (2026, 12, 9)


def test_prints_today():
    assert mr.prints_today(datetime(*JOBS).date()) == ["jobs_report"]
    assert mr.prints_today(datetime(*FOMC).date()) == ["fomc_meeting"]
    assert mr.prints_today(datetime(2026, 12, 3).date()) == []


def test_reaction_from_the_bar_before_the_print():
    # 08:25 .. 08:49: 100 until 08:29, then 101 from 08:30, 102 from 08:40
    closes = [100.0] * 5 + [101.0] * 10 + [102.0] * 10
    r = mr.reaction(_bars(JOBS, (8, 25), closes), datetime(*JOBS, 8, 30, tzinfo=ET))
    assert r["base_bar"].startswith("2026-12-04T08:29")
    assert r["ret_5m_pct"] == 1.0 and r["ret_15m_pct"] == 2.0 and r["error"] is None
    assert r["base_age_min"] == 1.0 and r["bars_in_window"] == 16      # 08:30..08:45
    assert r["lag_5m_min"] == 0.0 and r["lag_15m_min"] == 0.0


def test_a_sparse_pre_market_base_is_marked_stale():
    import pandas as pd
    idx = [datetime(*JOBS, 8, 9, tzinfo=ET), datetime(*JOBS, 8, 31, tzinfo=ET)]
    bars = pd.DataFrame({"Close": [100.0, 101.0]}, index=idx)
    r = mr.reaction(bars, datetime(*JOBS, 8, 30, tzinfo=ET))
    assert r["base_age_min"] == 21.0 and r["bars_in_window"] == 1
    assert r["bar_5m"] == r["bar_15m"] and r["lag_15m_min"] == 14.0


def test_no_base_bar():
    r = mr.reaction(_bars(JOBS, (8, 31), [101.0] * 20), datetime(*JOBS, 8, 30, tzinfo=ET))
    assert r["error"] == "no_base_bar" and r["ret_5m_pct"] is None


def test_record_on_a_jobs_morning_writes_returns_only():
    rows = []
    closes = [100.0] * 5 + [101.0] * 20
    out = mr.record(now=datetime(*JOBS, 8, 50, tzinfo=ET), fetch=lambda t: _bars(JOBS, (8, 25), closes),
                    held=["NVDA", "SPY"], write=lambda *a, **k: rows.append((a, k)))
    assert len(out) == 1 and len(rows) == 1
    rec = out[0]
    assert rec["print_type"] == "jobs_report" and list(rec["tickers"]) == ["SPY", "QQQ", "TLT", "NVDA"]
    assert rows[0][0][0] == "macro_print_reaction"
    assert all("price" not in k for v in rec["tickers"].values() for k in v)


def test_too_early_or_too_late_writes_nothing():
    rows = []
    w = lambda *a, **k: rows.append(a)
    f = lambda t: _bars(JOBS, (8, 25), [100.0] * 30)
    assert mr.record(now=datetime(*JOBS, 8, 40, tzinfo=ET), fetch=f, held=[], write=w) == []
    assert mr.record(now=datetime(*JOBS, 14, 20, tzinfo=ET), fetch=f, held=[], write=w) == []
    assert mr.record(now=datetime(2026, 12, 3, 8, 50, tzinfo=ET), fetch=f, held=[], write=w) == []
    assert rows == []


def test_fomc_runs_after_the_press_conference_and_a_failed_fetch_never_raises():
    def bad(t):
        raise RuntimeError("yahoo")
    w = lambda *a, **k: None
    assert mr.record(now=datetime(*FOMC, 14, 20, tzinfo=ET), fetch=bad, held=[], write=w) == []
    out = mr.record(now=datetime(*FOMC, 15, 35, tzinfo=ET), fetch=bad, held=[], write=w)
    assert out[0]["print_type"] == "fomc_meeting" and out[0]["windows_min"] == [5, 15, 45, 90]
    assert out[0]["tickers"]["SPY"]["error"] == "RuntimeError"


def test_beat_entries_and_not_a_brief_module():
    import tasks
    from agents import analyst
    sched = tasks.app.conf.beat_schedule
    assert sched["macro-print-reaction-am"]["task"] == "tasks.record_macro_print_reaction"
    assert sched["macro-print-reaction-pm"]["task"] == "tasks.record_macro_print_reaction"
    assert sched["macro-print-reaction-pm"]["schedule"].hour == {15}
    assert "ingestion.macro_reaction" not in analyst._BRIEF_MODULES
