"""scripts/exit_vs_plan_readout.py: each exit beside the plan active at the
exit (limitations audit 2026-12-06 15:23 #1)."""
import importlib.util
import inspect
import os
from datetime import date, datetime, timezone

_P = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "scripts", "exit_vs_plan_readout.py")
_spec = importlib.util.spec_from_file_location("exit_vs_plan_readout", _P)
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

T = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)


def _row(i, exit_price, plan=True, target=115.0, inval=93.0, src="broker_exit"):
    return {"outcome_id": i, "ticker": "AAA", "exit_date": T, "exit_source": src,
            "entry_price": 100.0, "exit_price": exit_price, "plan_id": 7 if plan else None,
            "target_price": target if plan else None, "invalidation_price": inval if plan else None}


def test_zones():
    assert M.zone_of(116, 115, 93, True) == "at_or_above_target"
    assert M.zone_of(115, 115, 93, True) == "at_or_above_target"
    assert M.zone_of(93, 115, 93, True) == "at_or_below_invalidation"
    assert M.zone_of(97, 115, 93, True) == "between"
    assert M.zone_of(97, None, None, True) == "no_levels"
    assert M.zone_of(97, 115, 93, False) == "no_plan"
    assert M.zone_of(float("nan"), 115, None, True) == "between"


def test_records_summary_render():
    recs = M.build_records([_row(1, 97.0), _row(2, 92.0), _row(3, 104.0, plan=False, src=None)])
    r1 = recs[0]
    assert r1["exit_vs_entry_pct"] == -3.0 and r1["to_target_pct"] == 18.56
    assert r1["to_invalidation_pct"] == -4.12 and r1["zone"] == "between"
    assert recs[2]["zone"] == "no_plan" and recs[2]["to_target_pct"] is None
    assert recs[2]["exit_source"] == "?"
    s = M.summarise(recs)
    assert s["broker_exit"]["n"] == 2 and s["broker_exit"]["between"] == 1
    assert s["broker_exit"]["at_or_below_invalidation"] == 1 and s["?"]["no_plan"] == 1
    txt = M.render(recs, s, date(2026, 11, 2), "live")
    assert "broker_exit: 2;" in txt and "+18.56" in txt and "none" in txt
    assert "(no exits)" in M.render([], {}, date(2026, 11, 2), "live")


def test_reads_only_and_plan_active_at_exit():
    src = inspect.getsource(M)
    for word in ("INSERT", "UPDATE ", "DELETE FROM", "commit("):
        assert word not in src, word
    sql = M._SQL
    assert "tp.created_at <= o.exit_date" in sql and "tp.closed_at >= o.exit_date" in sql
    fetch = inspect.getsource(M._fetch)
    assert "SET TRANSACTION READ ONLY" in fetch and "rollback()" in fetch


def test_main_refuses_without_the_pooler_port(monkeypatch, capsys):
    monkeypatch.setenv("SUPABASE_PORT", "5432")
    assert M.main([]) == 2 and "6543" in capsys.readouterr().err


def test_plan_closed_as_invalidate_shortly_before_the_exit_is_matched():
    sql = M._SQL
    assert "tp.close_reason = %(inval_reason)s" in sql and "%(lookback_h)s" in sql
    assert "closed_before_exit" in sql
    assert M.INVALIDATED_REASON == "price at or below invalidation"
    plans_src = open(os.path.join(os.path.dirname(os.path.dirname(_P)), "agents", "plans.py")).read()
    assert f'"INVALIDATE", close_reason="{M.INVALIDATED_REASON}"' in plans_src
    fetch = inspect.getsource(M._fetch)
    assert '"inval_reason": INVALIDATED_REASON' in fetch and "plan_closed_before_exit" in fetch


def test_plan_state_labels_and_render():
    rows = [_row(1, 92.0), dict(_row(2, 92.0), plan_closed_before_exit=True),
            _row(3, 104.0, plan=False)]
    recs = M.build_records(rows)
    assert [r["plan_state"] for r in recs] == ["active_at_exit", "invalidated_before_exit", "none"]
    assert recs[1]["zone"] == "at_or_below_invalidation"
    txt = M.render(recs, M.summarise(recs), date(2026, 11, 2), "live")
    assert "invalidated_before_exit 1" in txt and "active_at_exit 1" in txt and "none 1" in txt


def test_invalidated_within_24h_is_independent_of_the_matched_plan():
    sql = M._SQL
    assert "ti.close_reason = %(inval_reason)s" in sql and "COALESCE(inv.hit, false)" in sql
    assert "invalidated_within_24h" in inspect.getsource(M._fetch)
    # A re-seed after the breach: the newer plan is matched as active, but
    # the INVALIDATE close shortly before the exit still shows.
    rows = [dict(_row(1, 92.0), invalidated_within_24h=True), _row(2, 97.0)]
    recs = M.build_records(rows)
    assert recs[0]["plan_state"] == "active_at_exit" and recs[0]["invalidated_within_24h"] is True
    assert recs[1]["invalidated_within_24h"] is False
    txt = M.render(recs, M.summarise(recs), date(2026, 11, 2), "live")
    assert "inval 24h" in txt and "in the 24 h before the exit: 1 of 2" in txt
