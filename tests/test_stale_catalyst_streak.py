"""Record-only stale-catalyst streak (agents/stale_catalyst.py, roadmap 04eh):
on a held name's verdict, decision.stale_catalyst_streak records the
verdict's catalyst_stale and the position's run of flagged verdicts; and
scripts/stale_catalyst_readout.py. Prompt, brief, routing and gates are
unchanged."""
import json
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

import config
from agents import stale_catalyst as sc
from scripts import stale_catalyst_readout as ro

_REAL_RECORD = sc.stale_catalyst_streak_record      # conftest stubs it per test
NOW = datetime(2026, 11, 24, 18, 14, tzinfo=timezone.utc)


def _row(hours_ago, action="HOLD", bucket="Moonshot", date="ongoing", er=50.0, rec=None,
         malformed=None, return_malformed=False):
    return {"ts": NOW - timedelta(hours=hours_ago), "action": action, "bucket": bucket,
            "catalyst_date": date, "expected_return": er, "return_malformed": return_malformed,
            "malformed_fields": malformed, "rec": rec}


# ------------------------------------------------------------ derive_flag

def test_derive_flag_cases():
    at = NOW
    assert sc.derive_flag("HOLD", "Moonshot", "ongoing", 50, False, None, at) is True
    assert sc.derive_flag("HOLD", "Accelerator", None, 50, False, None, at) is True
    assert sc.derive_flag("HOLD", "Moonshot", "2026-11-30", 50, False, None, at) is False   # ~50 %/wk
    assert sc.derive_flag("HOLD", "Moonshot", "2027-11-30", 5, False, None, at) is True     # < 1 %/wk
    assert sc.derive_flag("HOLD", "Moonshot", "2026-11-30", None, False, None, at) is True
    assert sc.derive_flag("HOLD", "Moonshot", "2026-11-30", "abc", False, None, at) is True
    assert sc.derive_flag("HOLD", "Moonshot", "2026-11-30", True, False, None, at) is True   # bool: none
    assert sc.derive_flag("HOLD", "Moonshot", "2026-11-30", 50, True, None, at) is True     # malformed er
    assert sc.derive_flag("HOLD", "Compounder", "ongoing", 50, False, None, at) is False
    assert sc.derive_flag("TRIM", "Moonshot", "ongoing", 50, False, None, at) is False
    assert sc.derive_flag("HOLD", None, "ongoing", 50, False, None, at) is None
    assert sc.derive_flag("WATCH", "Moonshot", "ongoing", 50, False, ["catalyst"], at) is None
    assert sc.derive_flag("HOLD", "Moonshot", 20261130, 50, False, None, at) is None
    assert sc.derive_flag("WATCH", "Moonshot", "2026-12-20", None, True, None, at) is None


def test_derive_flag_uses_the_row_time_as_now():
    """A catalyst 3 weeks out at 50 %: not stale then; a year later the date
    is past (floored to 1 day), still a high rate; at 1 % it's the rate."""
    d = (NOW + timedelta(days=21)).date().isoformat()
    assert sc.derive_flag("HOLD", "Moonshot", d, 2.0, False, None, NOW) is True        # 0.67 %/wk
    assert sc.derive_flag("HOLD", "Moonshot", d, 2.0, False, None,
                          NOW + timedelta(days=20)) is False                        # 2 %/1 day


# ------------------------------------------------------------ parity with the analyst

def _analyze(action, bucket, date, er, held=True, boom=False):
    reply = {
        "action": action, "conviction": 6, "thesis_strength": 3, "catalyst_quality": 3,
        "valuation_risk_reward": 3, "data_completeness": 4, "thesis_bucket": bucket,
        "thesis_summary": "test", "expectation_gap": {},
        "catalyst": {"event": "milestone", "date": date, "is_priced_in": False},
        "valuation": {}, "upside_downside_ratio": 3.0, "key_risks": [], "pass_to_risk": False,
        "reasoning": "x" * 600,
        "sources": [{"type": "news", "detail": "a"}, {"type": "fundamentals_data", "detail": "b"}],
    }
    if er is not None:
        reply["expected_return_pct"] = er
    seen, order = [], []

    def _call(*a, **k):
        order.append("call")
        return json.dumps(reply)

    def _record(*a, **k):
        order.append("record")
        seen.append((a, k))
        if boom:
            raise RuntimeError("x")
        return {"version": 1, "probe": True}
    patches = [
        patch("agents.analyst._call_ollama", side_effect=_call),
        patch("agents.stale_catalyst.stale_catalyst_streak_record", side_effect=_record),
        patch("knowledge_loader.load_thesis", return_value=""),
        patch("knowledge_loader.load_philosophy", return_value=""),
        patch("agents.market_regime.get_cached_regime",
              return_value={"regime": "Neutral", "score": 50, "reasoning": ""}),
        patch("agents.chase_risk.compute_chase_risk", return_value=None),
        patch("agents.price_action.compute_price_action", return_value=None),
        patch("agents.price_action.compute_trend_template", return_value=None),
        patch("db.get_fundamentals", return_value={"market_cap": 1_000_000_000}),
        patch("db.get_latest_signal_for", return_value=None),
        patch("db.get_conviction_calibration", return_value=[]),
        patch("feed.emit"),
    ]
    candidate = {"ticker": "IONQ", "role": bucket, "tier": "Speculative", "sector": "Quantum",
                 "held": held}
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        log_signal = stack.enter_context(patch("db.log_signal", return_value=7))
        from agents.analyst import analyze
        result = analyze(candidate, situation_brief="brief")
    return result, log_signal, seen, order


_SOON = (datetime.now(timezone.utc) + timedelta(days=5)).date().isoformat()
_FAR = (datetime.now(timezone.utc) + timedelta(days=300)).date().isoformat()
_PARITY = [(a, b, d, er)
           for a in ("HOLD", "TRIM")
           for b in ("Moonshot", "Accelerator", "Compounder")
           for d, er in (("ongoing", 40.0), (_SOON, 40.0), (_FAR, 5.0), (_SOON, None),
                         (_SOON, "n/a"), ("2026-13-99", 40.0))]


@pytest.mark.parametrize("action,bucket,date,er", _PARITY)
def test_derived_flag_matches_the_analysts_own_flag(action, bucket, date, er):
    result, log_signal, seen, _ = _analyze(action, bucket, date, er)
    (args, _), = seen
    live = args[2]
    assert live == result["catalyst_stale"]
    d = log_signal.call_args_list[0].kwargs["decision"]
    derived = sc.derive_flag(d["final_action"], result["thesis_bucket"],
                             (d["model_output"].get("catalyst") or {}).get("date"),
                             d["model_output"].get("expected_return_pct"),
                             d["return_malformed"], d["malformed_fields"],
                             datetime.now(timezone.utc))
    assert derived == live
    # The truncated reasoning loses the stale suffix: why the row needs a record.
    assert "STALE CATALYST" not in log_signal.call_args_list[0].kwargs["reasoning"]


def test_the_plan_carries_the_bucket_the_rule_used():
    result, log_signal, _, _ = _analyze("HOLD", "Moonshot", "ongoing", 40.0)
    prov = log_signal.call_args_list[0].kwargs["provenance"]
    if isinstance(prov.get("plan"), dict):
        assert prov["plan"]["sizing_bucket"] == result["thesis_bucket"]


def test_analyst_records_it_after_the_call_on_the_verdict_row_only():
    result, log_signal, seen, order = _analyze("HOLD", "Moonshot", "ongoing", 40.0)
    assert order == ["call", "record"]
    (args, _), = seen
    assert args[0] == "IONQ"
    assert args[1] == "HOLD"
    assert args[2] is True
    assert args[3] is True
    v = log_signal.call_args_list[0].kwargs
    assert v["decision"]["stale_catalyst_streak"] == {"version": 1, "probe": True}
    assert "stale_catalyst_streak" not in v["provenance"]
    assert "stale_catalyst_streak" not in result


def test_unheld_names_pass_held_false():
    _, _, seen, _ = _analyze("WATCH", "Moonshot", "ongoing", 40.0, held=False)
    assert seen[0][0][3] is False


def test_a_raising_record_leaves_the_verdict_alone():
    result, log_signal, _, _ = _analyze("HOLD", "Moonshot", "ongoing", 40.0, boom=True)
    assert log_signal.call_args_list[0].kwargs["decision"]["stale_catalyst_streak"] == {
        "error": "RuntimeError"}
    assert result["action"] == "HOLD"


# ------------------------------------------------------------ streak

def test_streak_counts_back_to_the_last_unflagged_verdict():
    prior = [_row(2), _row(20), _row(30, date="2026-11-30"), _row(50)]
    s = sc.streak(True, NOW, prior)
    assert s["verdicts"] == 3
    assert s["sessions"] == 2                    # 11-24 and 11-23 ET
    assert s["first_flag_at"] == (NOW - timedelta(hours=20)).isoformat()
    assert s["first_flag_session"] == "2026-11-23"
    assert s["stopped_by"] == "non_stale_verdict"
    assert s["derived_rows"] == 2
    assert s["verdicts_read"] == 5
    assert s["flagged_read"] == 4
    assert s["unknown_read"] == 0


def test_streak_reaches_entry_or_the_row_cap():
    assert sc.streak(True, NOW, [_row(2)])["stopped_by"] == "entry"
    assert sc.streak(True, NOW, [_row(2)], complete=False)["stopped_by"] == "row_limit"
    s = sc.streak(True, NOW, [])
    assert s["verdicts"] == 1
    assert s["sessions"] == 1
    assert s["first_flag_session"] == "2026-11-24"


def test_an_unknown_row_ends_the_run_and_says_so():
    s = sc.streak(True, NOW, [_row(2), _row(4, bucket=None), _row(6)])
    assert s["verdicts"] == 2
    assert s["stopped_by"] == "unknown_verdict"
    assert s["unknown_read"] == 1


def test_a_recorded_flag_wins_over_the_derived_one():
    rec_false = {"version": 1, "catalyst_stale": False}
    s = sc.streak(True, NOW, [_row(2, rec=rec_false)])        # derived would say True
    assert s["verdicts"] == 1
    assert s["stopped_by"] == "non_stale_verdict"
    rec_true = {"version": 1, "catalyst_stale": True}
    s = sc.streak(True, NOW, [_row(2, action="TRIM", rec=rec_true)])
    assert s["verdicts"] == 2
    assert s["derived_rows"] == 0
    assert sc.row_flag(_row(2, rec={"version": 1, "error": "X"}))[1] == "derived"


def test_a_current_verdict_that_isnt_flagged_has_no_streak():
    assert sc.streak(False, NOW, [_row(2)])["stopped_by"] == "current_not_stale"
    assert sc.streak(None, NOW, [_row(2)])["stopped_by"] == "current_unknown"
    assert sc.streak(False, NOW, [_row(2)])["verdicts"] == 0


# ------------------------------------------------------------ the record

@pytest.fixture
def record(monkeypatch):
    monkeypatch.setattr(sc, "stale_catalyst_streak_record", _REAL_RECORD)
    monkeypatch.setattr(config, "STALE_CATALYST_STREAK_ENABLED", True)
    return _REAL_RECORD


def test_none_when_off_or_not_held(record, monkeypatch):
    assert record("IONQ", "HOLD", True, False) is None
    monkeypatch.setattr(config, "STALE_CATALYST_STREAK_ENABLED", False)
    assert record("IONQ", "HOLD", True, True) is None


def test_an_unflagged_verdict_reads_nothing(record):
    with patch.object(sc, "_read", side_effect=AssertionError("read")) as r:
        rec = record("IONQ", "HOLD", False, True, now=NOW)
    assert not r.called
    assert rec["read"] == "skipped_not_stale"
    assert rec["catalyst_stale"] is False
    assert rec["verdicts"] == 0
    assert rec["stopped_by"] == "current_not_stale"
    assert record("IONQ", "WATCH", None, True, now=NOW)["stopped_by"] == "current_unknown"


@pytest.mark.parametrize("action", ["TRIM", "EXIT", "SELL"])
@pytest.mark.parametrize("flag", [True, False, None])
def test_a_sell_verdict_reads_nothing(record, action, flag):
    with patch.object(sc, "_read", side_effect=AssertionError("read")) as r:
        rec = record("IONQ", action, flag, True, now=NOW)
    assert not r.called
    assert rec == {"version": 1, "action": action, "catalyst_stale": flag,
                   "streak": None, "basis": "sell"}


def test_a_flagged_verdict_records_its_run(record):
    entry = NOW - timedelta(days=6)
    with patch.object(sc, "_read", return_value=(entry, "position_stops.opened_at",
                                                 [_row(2), _row(25, date="2026-11-30")], True)) as r:
        rec = record("IONQ", "HOLD", True, True, now=NOW)
    assert r.call_args.args == ("IONQ", 1000, NOW)
    assert rec["read"] == "ok"
    assert rec["entry_at"] == entry.isoformat()
    assert rec["entry_basis"] == "position_stops.opened_at"
    assert rec["verdicts"] == 2
    assert rec["sessions"] == 1
    assert rec["stopped_by"] == "non_stale_verdict"
    assert rec["read_timeout_ms"] == 1000
    assert isinstance(rec["elapsed_ms"], int)
    assert json.dumps(rec)


def test_a_failed_read_is_recorded_not_raised(record):
    with patch.object(sc, "_read", side_effect=TimeoutError("statement timeout")):
        rec = record("IONQ", "HOLD", True, True, now=NOW)
    assert rec["read"] == "error: TimeoutError"
    assert "verdicts" not in rec


def test_never_raises(record):
    with patch.object(sc, "streak", side_effect=ValueError("x")), \
         patch.object(sc, "_read", return_value=(None, "lookback_30d", [], True)):
        assert record("IONQ", "HOLD", True, True, now=NOW) == {"version": 1, "error": "ValueError"}


class _Cur:
    def __init__(self, log, stop_row, rows):
        self.log, self.stop_row, self.rows, self._last = log, stop_row, rows, None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, args=None):
        self.log.append((sql, args))
        self._last = sql

    def fetchone(self):
        return self.stop_row

    def fetchall(self):
        return self.rows


class _Conn:
    def __init__(self, cur):
        self.cur, self.rolled = cur, 0

    def cursor(self):
        return self.cur

    def rollback(self):
        self.rolled += 1


def test_read_is_bounded_rolled_back_and_select_only(monkeypatch):
    import db
    log, put = [], []
    entry = NOW - timedelta(days=6)
    rows = [(NOW - timedelta(hours=2), "HOLD", "Moonshot", "ongoing", 50.0, "false", None, None)]
    conn = _Conn(_Cur(log, (entry,), rows))
    monkeypatch.setattr(db, "_get_conn", lambda: conn)
    monkeypatch.setattr(db, "_put_conn", lambda c: put.append(c))
    got_entry, basis, prior, complete = sc._read("IONQ", 750, NOW)
    assert log[0] == ("SET LOCAL statement_timeout = 750", None)
    assert all(sql.lstrip().upper().startswith("SELECT") for sql, _ in log[1:])
    assert log[2][1][2] == entry
    assert conn.rolled == 1
    assert put == [conn]
    assert got_entry == entry
    assert basis == "position_stops.opened_at"
    assert complete is True
    assert prior[0]["bucket"] == "Moonshot"
    assert prior[0]["return_malformed"] is False


def test_read_without_a_stop_row_looks_back_30_days(monkeypatch):
    import db
    log = []
    conn = _Conn(_Cur(log, None, []))
    monkeypatch.setattr(db, "_get_conn", lambda: conn)
    monkeypatch.setattr(db, "_put_conn", lambda c: None)
    entry, basis, prior, _ = sc._read("IONQ", 1000, NOW)
    assert entry is None
    assert basis == "lookback_30d"
    assert log[2][1][2] == NOW - timedelta(days=30)


def test_read_rolls_back_on_a_failure(monkeypatch):
    import db

    class _Bad(_Cur):
        def execute(self, sql, args=None):
            raise TimeoutError("canceling statement due to statement timeout")
    conn, put = _Conn(_Bad([], None, [])), []
    monkeypatch.setattr(db, "_get_conn", lambda: conn)
    monkeypatch.setattr(db, "_put_conn", lambda c: put.append(c))
    with pytest.raises(TimeoutError):
        sc._read("IONQ", 1000, NOW)
    assert conn.rolled == 1
    assert put == [conn]


# ------------------------------------------------------------ readout

def _ionq_rows():
    """IONQ-shaped since entry, oldest first: S S n n S n S n S."""
    pattern = "SSnnSnSnS"
    return [_row(100 - 10 * i, date="ongoing" if c == "S" else "2026-11-30")
            for i, c in enumerate(pattern)]


def test_position_summary_lists_runs_and_the_current_streak():
    s = ro.position_summary(_ionq_rows())
    assert s["verdicts"] == 9
    assert s["flagged"] == 5
    assert s["derived"] == 9
    assert [r["verdicts"] for r in s["runs"]] == [2, 1, 1, 1]
    assert s["current"]["verdicts"] == 1
    assert s["current"]["stopped_by"] == "non_stale_verdict"
    assert sum(d["verdicts"] for d in s["days"].values()) == 9
    assert s["recent"] == {"verdicts": 9, "flagged": 5, "unknown": 0}


def test_recent_share_counts_only_the_last_n():
    rows = [_row(300 - i, date="ongoing") for i in range(5)] + _ionq_rows()
    s = ro.position_summary(rows)
    assert s["recent"]["verdicts"] == ro.RECENT_N
    assert s["recent"]["flagged"] == 6          # 1 of the 5 older S rows + the 5 in the pattern
    text = ro.render({"IONQ": {"entry_at": NOW - timedelta(days=6), "summary": s}})
    assert "| IONQ | 10 | 6 | 0 | 60% |" in text


def test_position_summary_with_a_flagged_tail():
    rows = _ionq_rows() + [_row(1)]
    s = ro.position_summary(rows)
    assert s["current"]["verdicts"] == 2
    assert s["runs"][-1]["verdicts"] == 2
    assert ro.position_summary([])["current"] is None


def test_render_has_the_tables_and_no_dollars():
    text = ro.render({"IONQ": {"entry_at": NOW - timedelta(days=6),
                               "summary": ro.position_summary(_ionq_rows())}})
    assert "| IONQ | 2026-11-18 13:14 | 9 | 5 | 0 | 9 | 1 / 1 |" in text
    assert "### Runs of consecutive stale-catalyst verdicts" in text
    assert "$" not in text


def test_readout_refuses_without_the_pooler_port(monkeypatch, capsys):
    monkeypatch.setenv("SUPABASE_PORT", "5432")
    with patch.object(ro, "_fetch") as f:
        assert ro.main([]) == 2
    assert not f.called
    assert "6543" in capsys.readouterr().err


def test_readout_main(monkeypatch, capsys):
    monkeypatch.setenv("SUPABASE_PORT", "6543")
    with patch.object(ro, "_fetch", return_value={"IONQ": {"entry_at": NOW, "rows": _ionq_rows()}}) as f:
        assert ro.main(["--ticker", "ionq"]) == 0
    assert f.call_args.args == ("live", "IONQ")
    assert "1 held positions" in capsys.readouterr().out


def test_the_parity_cases_cover_stale_and_not_stale():
    flags = {}
    for a, b, d, er in _PARITY:
        _, _, seen, _ = _analyze(a, b, d, er)
        flags.setdefault((a, b), set()).add(seen[0][0][2])
    assert flags[("HOLD", "Moonshot")] == {True, False}
    assert flags[("HOLD", "Accelerator")] == {True, False}
    assert flags[("HOLD", "Compounder")] == {False}
    assert flags[("TRIM", "Moonshot")] == {False}
