"""model_flag_sale_review: pure joining and classification, no DB."""
import importlib.util
import os
from datetime import datetime, timedelta, timezone

_p = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "scripts", "model_flag_sale_review.py")
_spec = importlib.util.spec_from_file_location("model_flag_sale_review", _p)
M = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(M)

T0 = datetime(2026, 12, 8, 15, 0, tzinfo=timezone.utc)


def h(x):
    return T0 + timedelta(hours=x)


def verdicts(*rows):
    # (id, hours offset, symbol, signal, final, model, confidence)
    return M.build_verdicts([(i, h(o), s, sig, f, m, c) for i, o, s, sig, f, m, c in rows])


def approval(i, risk=None, ticker="AAA", action="TRIM"):
    return {"id": i, "ticker": ticker, "action": action, "conviction": 6, "status": "PENDING",
            "timestamp": T0, "risk_json": risk}


def test_source():
    assert M.source_of({"trim_exit": {"reason": "x"}}) == "rule"
    assert M.source_of({"other": 1}) == "model_flag"
    assert M.source_of(None) == "model_flag"


def test_label_precedence():
    assert M.verdict_label("EXIT", "TRIM", "BUY") == "EXIT"
    assert M.verdict_label(None, "TRIM", "BUY") == "TRIM"
    assert M.verdict_label(None, None, "HOLD") == "HOLD"


def test_prior_and_next():
    v = verdicts((1, -30, "AAA", "HOLD", None, None, 0.5),
                 (2, -2, "AAA", "TRIM", "TRIM", None, 0.7),
                 (3, -1, "BBB", "ADD", None, None, 0.9),
                 (4, 3, "AAA", "HOLD", None, "HOLD", 0.6),
                 (5, 5, "AAA", "ADD", None, None, 0.6))
    n = M.neighbours(T0, "AAA", v)
    assert n["trigger"] == {"label": "TRIM", "conviction": 7.0, "hours_before": 2.0}
    assert n["prior"] == {"label": "HOLD", "conviction": 5.0, "hours_before": 30.0}
    assert n["next"] == {"label": "HOLD", "conviction": 6.0, "hours_after": 3.0}


def test_next_outside_24h_and_none():
    v = verdicts((1, 30, "AAA", "HOLD", None, None, 0.5))
    n = M.neighbours(T0, "AAA", v)
    assert n["trigger"] is None and n["prior"] is None and n["next"] is None


def test_verdict_at_event_time_is_trigger_not_next():
    v = verdicts((1, 0, "AAA", "TRIM", None, None, 0.6))
    n = M.neighbours(T0, "AAA", v)
    assert n["trigger"]["hours_before"] == 0.0 and n["prior"] is None and n["next"] is None


def test_naive_timestamps_treated_as_utc():
    v = M.build_verdicts([(1, datetime(2026, 12, 8, 17, 0), "AAA", "HOLD", None, None, 0.5)])
    assert M.neighbours(T0, "AAA", v)["next"]["hours_after"] == 2.0


def test_records_reversal_and_summary():
    v = verdicts((1, 2, "AAA", "HOLD", None, None, 0.5),
                 (2, 2, "CCC", "EXIT", None, None, 0.8),
                 (3, 1, "DDD", "OPEN", None, None, 0.8))
    appr = [approval(10, ticker="AAA"),                         # model_flag, reversed
            approval(11, risk={"trim_exit": {}}, ticker="AAA"),  # rule: never counted reversed
            approval(12, ticker="CCC", action="EXIT")]           # model_flag, confirmed
    guards = [{"id": 20, "ticker": "DDD", "action": "TRIM", "conviction": 5.0, "timestamp": T0}]
    recs = M.build_records(appr, guards, v)
    by = {(r["kind"], r["id"]): r for r in recs}
    assert by[("approval", 10)]["reversed"] and by[("approval", 10)]["source"] == "model_flag"
    assert not by[("approval", 11)]["reversed"] and by[("approval", 11)]["source"] == "rule"
    assert not by[("approval", 12)]["reversed"]
    assert by[("blocked", 20)]["reversed"] and by[("blocked", 20)]["status"] == "BLOCKED"
    s = M.summarise(recs)
    assert s["approvals_by_source"] == {"rule": 1, "model_flag": 2}
    assert s["blocked_model_flag"] == 1 and s["model_flag_total"] == 3
    assert s["reversed_within_24h"] == 2
    assert s["reversed_approvals"] == [10] and s["reversed_blocked"] == [20]
    assert s["reversed_by_status"] == {"BLOCKED": 1, by[("approval", 10)]["status"] or "?": 1}
    assert "reversals by approval status" in M.render(recs, s, T0.date(), T0.date(), "live")


def test_render_has_no_rows_and_rows():
    s = M.summarise([])
    txt = M.render([], s, datetime(2026, 12, 7).date(), datetime(2026, 12, 9).date(), "live")
    assert "(no rows)" in txt and "Summary" in txt
    recs = M.build_records([approval(1)], [], verdicts((1, -1, "AAA", "TRIM", None, None, None)))
    txt = M.render(recs, M.summarise(recs), datetime(2026, 12, 7).date(),
                   datetime(2026, 12, 9).date(), "live")
    assert "model_flag" in txt and "TRIM/? -1h" in txt and "none" in txt
