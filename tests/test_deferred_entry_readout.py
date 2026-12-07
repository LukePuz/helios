"""scripts/deferred_entry_readout.py: OPEN/ADD approvals by session and
outcome (limitations audit 2026-12-06 11:23 #1)."""
import importlib.util
import inspect
import os
from datetime import date, datetime, timezone

_P = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "scripts", "deferred_entry_readout.py")
_spec = importlib.util.spec_from_file_location("deferred_entry_readout", _P)
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)


def _row(i, ts, status, reason=None, decided=None, action="OPEN"):
    return {"id": i, "timestamp": ts, "ticker": "AAA", "action": action, "conviction": 7,
            "status": status, "status_reason": reason, "decided_at": decided}


def test_session_class():
    assert M.session_of(datetime(2026, 12, 7, 14, 30, tzinfo=timezone.utc)) == "in_session"   # 09:30 ET Mon
    assert M.session_of(datetime(2026, 12, 7, 14, 29, tzinfo=timezone.utc)) == "outside"
    assert M.session_of(datetime(2026, 12, 7, 21, 0, tzinfo=timezone.utc)) == "outside"      # 16:00 ET
    assert M.session_of(datetime(2026, 12, 6, 16, 0, tzinfo=timezone.utc)) == "outside"      # Sunday
    assert M.session_of(datetime(2026, 12, 7, 15, 0)) == "in_session"                        # naive = UTC


def test_outcome_class_matches_stored_reasons():
    assert M.outcome_of("APPROVED", "") == "executed"
    assert M.outcome_of("FAILED", "skipped: price still stale after retries") == "stale_price"
    assert M.outcome_of("EXPIRED", "superseded: newer HOLD verdict (conviction 0.7) at x") == "superseded"
    assert M.outcome_of("EXPIRED", "deferred entry 17h old (> 16h), re-analysed") == "age_expired"
    assert M.outcome_of("PENDING", None) == "pending"
    assert M.outcome_of("FAILED", "deferred: stale price, re-check scheduled") == "in_flight"
    assert M.outcome_of("FAILED", "deferred: waiting for gap confirmation, re-check scheduled") == "in_flight"
    assert M.outcome_of("FAILED", "skipped: opening gap fading") == "gap_fading"
    assert M.outcome_of("FAILED", "skipped: opening gap unconfirmed after max checks") == "gap_unconfirmed"
    assert M.outcome_of("FAILED", "skipped: gap check could not run") == "gap_unconfirmed"
    assert M.outcome_of("FAILED", "skipped: price drifted since sizing") == "drift"
    assert M.outcome_of("FAILED", "skipped: not enough buying room") == "skipped_other"
    assert M.outcome_of("FAILED", "failed: exception during execution") == "other:FAILED"
    assert M.outcome_of("REJECTED", "x") == "other:REJECTED"
    assert M.outcome_of(None, None) == "other:?"


def test_records_summary_and_render():
    t_in = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)
    t_out = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
    rows = [_row(2, t_out, "FAILED", "skipped: price still stale after retries",
                 datetime(2026, 12, 7, 14, 39, 51, tzinfo=timezone.utc)),
            _row(1, t_in, "APPROVED", None, datetime(2026, 12, 7, 15, 1, tzinfo=timezone.utc)),
            _row(3, t_out, "EXPIRED", "superseded: newer WATCH verdict", None, "ADD")]
    recs = M.build_records(rows, {2: (4, 0)})
    assert [r["id"] for r in recs] == [2, 3, 1]
    assert recs[0]["minutes_to_outcome"] == 159.8 and recs[1]["minutes_to_outcome"] is None
    s = M.summarise(recs)
    assert s["in_session"] == {"n": 1, "executed": 1, "in_flight": 0, "stale_price": 0,
                               "gap_fading": 0, "gap_unconfirmed": 0, "drift": 0,
                               "skipped_other": 0, "superseded": 0, "age_expired": 0,
                               "pending": 0, "other": 0}
    assert recs[0]["yf_fallback"] == (4, 0) and recs[2]["yf_fallback"] is None
    assert s["outside"]["n"] == 2 and s["outside"]["stale_price"] == 1 and s["outside"]["superseded"] == 1
    txt = M.render(recs, s, date(2026, 11, 2), "live")
    assert "outside: 2; executed 0, in_flight 0, stale_price 1" in txt and "superseded 1" in txt
    assert "12-07 Mon 07:00" in txt and "4/0" in txt
    empty = M.render([], M.summarise([]), date(2026, 11, 2), "live")
    assert "(no rows)" in empty and "in_session: 0" in empty


def test_reads_only_and_prints_no_amounts():
    src = inspect.getsource(M)
    for word in ("INSERT", "UPDATE ", "DELETE FROM", "commit(", "position_size_pct",
                 "risk_json", "stop_loss_price"):
        assert word not in src, word
    fetch = inspect.getsource(M._fetch)
    assert "SET TRANSACTION READ ONLY" in fetch and "rollback()" in fetch


def test_main_refuses_without_the_pooler_port(monkeypatch, capsys):
    monkeypatch.setenv("SUPABASE_PORT", "5432")
    assert M.main([]) == 2
    assert "6543" in capsys.readouterr().err
