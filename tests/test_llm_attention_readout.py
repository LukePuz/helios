"""LLM attention readout (audit #7): per ET session, each ticker's analyst
calls and share of LLM minutes, the waits of other tickers' calls while it
held the single LLM lane, and the waits over 10/30/60 min. Read-only
script; no DB here."""
import importlib.util
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

_P = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "scripts", "llm_attention_readout.py")
_spec = importlib.util.spec_from_file_location("llm_attention_readout_t", _P)
lar = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lar)

T0 = datetime(2026, 11, 24, 13, 0, tzinfo=timezone.utc)       # 08:00 ET


def _row(ticker, enq_min, start_min, dur_min, row_min=None, wait=True):
    enq, start = T0 + timedelta(minutes=enq_min), T0 + timedelta(minutes=start_min)
    trig = {"llm_enqueued_at": enq.isoformat(), "llm_started_at": start.isoformat(),
            "llm_attempt": 0}
    if wait:
        trig["llm_queue_wait_s"] = round((start - enq).total_seconds(), 1)
    row_ts = T0 + timedelta(minutes=start_min + dur_min if row_min is None else row_min)
    return (ticker, row_ts, trig, {"total_duration": int(dur_min * 60e9), "eval_count": 9})


def test_one_call_that_wrote_two_rows_counts_once():
    v = _row("NVDA", 0, 0, 2)
    route = (v[0], v[1] + timedelta(seconds=3), v[2], v[3])          # e.g. ROUTE_ZERO_SHARES
    cs = lar.calls([v, route, _row("NVDA", 0.5, 2, 2)])
    assert len(cs) == 2 and [c["dur_s"] for c in cs] == [120.0, 120.0]


def test_calls_without_duration_or_llm_call_are_dropped():
    good = _row("AMD", 0, 0, 1)
    rows = [good, ("AMD", T0, good[2], None), ("AMD", T0, good[2], {"total_duration": None}),
            ("AMD", T0, good[2], {"total_duration": 0}), ("AMD", T0, good[2], "x")]
    assert len(lar.calls(rows)) == 1


def test_a_call_without_a_start_is_placed_by_row_time_and_has_no_wait():
    end = T0 + timedelta(minutes=5)
    (c,) = lar.calls([("MSFT", end, {}, {"total_duration": int(60e9)})])
    assert c["start"] == end - timedelta(minutes=1) and c["start_from_row"] is True
    assert c["wait_s"] is None and c["enqueued"] is None


def test_the_wait_is_derived_when_only_the_timestamps_were_recorded():
    (c,) = lar.calls([_row("TSLA", 0, 3, 1, wait=False)])
    assert c["wait_s"] == 180.0


def test_waits_behind_a_holder_are_attributed_to_it():
    # NVDA holds 0-10 and 10-20; MSFT queued at 1 starts at 20 (wait 19,
    # all of it behind NVDA); AMD queued at 21 starts at 25 behind MSFT.
    rows = [_row("NVDA", 0, 0, 10), _row("NVDA", 0.5, 10, 10), _row("MSFT", 1, 20, 5),
            _row("AMD", 21, 25, 5)]
    (d, s), = lar.by_session(lar.calls(rows)).items()
    assert d == "2026-11-24" and s["calls"] == 4 and s["llm_s"] == 30 * 60
    nv, ms, amd = (s["per_ticker"][t] for t in ("NVDA", "MSFT", "AMD"))
    assert (nv["calls"], round(nv["share"], 3), nv["others_blocked"]) == (2, 0.667, 1)
    assert nv["others_wait_med_s"] == nv["others_wait_p90_s"] == 19 * 60
    assert nv["others_overlap_s"] == 19 * 60
    # NVDA's own second call waited behind NVDA: not counted as an "other".
    assert ms["others_blocked"] == 1 and ms["others_overlap_s"] == 4 * 60
    assert amd["others_blocked"] == 0 and amd["others_wait_med_s"] is None
    assert s["waited_over"] == {10: 1, 30: 0, 60: 0}
    assert nv["pre_open_s"] == 20 * 60          # 08:00-08:20 ET, all before the open


def test_the_wait_marks_and_the_open_boundary():
    rows = [_row("A", 0, 11, 1), _row("B", 0, 31, 1), _row("C", 0, 61, 1), _row("D", 0, 10, 1),
            _row("E", 80, 85, 10)]                          # E runs 09:25-09:35 ET
    (s,) = lar.by_session(lar.calls(rows)).values()
    assert s["waited_over"] == {10: 3, 30: 2, 60: 1}         # exactly 10 min is not over 10
    assert s["per_ticker"]["E"]["pre_open_s"] == 5 * 60


def test_sessions_split_on_the_et_date():
    late = (T0 + timedelta(hours=15)).isoformat()            # 23:00 ET the same day
    next_day = (T0 + timedelta(hours=17)).isoformat()        # 01:00 ET the next day
    rows = [("A", T0, {"llm_started_at": late}, {"total_duration": int(60e9)}),
            ("A", T0, {"llm_started_at": next_day}, {"total_duration": int(60e9)})]
    assert list(lar.by_session(lar.calls(rows))) == ["2026-11-24", "2026-11-25"]


@pytest.mark.parametrize("xs, med, p90", [([], None, None), ([5], 5, 5),
                                          (list(range(1, 11)), 5, 9), ([3, 1, 2], 2, 3)])
def test_nearest_rank_percentiles(xs, med, p90):
    assert lar._pctl(xs, 0.5) == med and lar._pctl(xs, 0.9) == p90


def test_readout_text():
    rows = [_row("NVDA", 0, 0, 10), _row("MSFT", 1, 10, 5),
            ("TER", T0 + timedelta(minutes=40), {}, {"total_duration": int(60e9)})]
    text = lar.readout(lar.by_session(lar.calls(rows)))
    assert "## 2026-11-24" in text
    assert "3 calls, 16.0 LLM min." in text and "Waited >10 min: 0, >30 min: 0, >60 min: 0." in text
    assert "| NVDA | 1 | 10.0 | 62% | 10.0 | 1 | 9.0 | 9.0 | 9.0 |" in text
    assert "| TER | 1 | 1.0 | 6% | 1.0 | 0 | - | - | 0.0 |" in text
    assert "1 call(s) had no llm_started_at" in text and "research choice (Luke)" in text
    for word in ("should", "recommend"):
        assert word not in text.lower() and word not in open(_P).read().lower()


def test_refuses_without_the_transaction_pooler_and_is_read_only(monkeypatch):
    monkeypatch.setenv("SUPABASE_PORT", "5432")
    with patch.object(lar, "_fetch") as f:
        assert lar.main([]) == 2
    f.assert_not_called()
    src = open(_P).read()
    assert "READ ONLY" in src and "rollback()" in src
    for verb in ("INSERT", "UPDATE ", "DELETE", "set_state", "log_activity"):
        assert verb not in src


def test_main_prints_only_sessions_from_since(monkeypatch, capsys):
    monkeypatch.setenv("SUPABASE_PORT", "6543")
    early = ("A", T0 - timedelta(days=1), {"llm_started_at": (T0 - timedelta(days=1)).isoformat()},
             {"total_duration": int(60e9)})
    with patch.object(lar, "_fetch", return_value=[early, _row("B", 0, 0, 1)]):
        assert lar.main(["--since", "2026-11-24"]) == 0
    out = capsys.readouterr().out
    assert "## 2026-11-24" in out and "## 2026-11-23" not in out
