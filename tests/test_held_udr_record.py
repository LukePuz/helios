"""held_udr: on a held name's verdict, the UDR stated at entry (the open
lots' approvals) next to the UDR stated now. Record only, written after the
model call; never raises; the prompt and brief templates are unchanged."""
import json
from contextlib import ExitStack
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from agents import analyst


def _lot(aid, ticker="NVDA", action="OPEN", day=3):
    return {"approval_id": aid, "ticker": ticker, "action": action,
            "entry_date": datetime(2026, 11, day, 15, tzinfo=timezone.utc)}


def _approval(udr=None, sizing_udr=None):
    rj = {"udr_at_sizing": {"udr": sizing_udr, "model_udr": udr}} if sizing_udr is not None else {}
    return {"analyst_json": {"upside_downside_ratio": udr} if udr is not None else {},
            "risk_json": rj}


def _inputs(ticker, lots, approvals, plan=None, stop_price=None):
    """What _held_udr_inputs returns for these rows: the ticker's lots
    (UPPER(ticker) match, oldest first) and the first and last lot's approvals."""
    mine = [lot for lot in lots if (lot.get("ticker") or "").upper() == ticker.upper()]
    ids = {lot["approval_id"] for lot in mine[:1] + mine[-1:] if lot.get("approval_id")}
    return {"lots": mine, "approvals": {i: approvals[i] for i in ids if i in approvals},
            "plan": plan, "stop_price": stop_price, "plan_error": None, "stop_error": None}


def _record(parsed, lots, approvals, plan=None, stop_price=None, brief=None):
    with patch("agents.analyst._held_udr_inputs",
               side_effect=lambda t: _inputs(t, lots, approvals, plan, stop_price)) as goo:
        rec = analyst._held_udr_record("NVDA", parsed, brief)
    return rec, goo


# --- _udr_num ---------------------------------------------------------------

@pytest.mark.parametrize("raw,want", [(2.5, 2.5), ("3.1", 3.1), (0, 0.0), (None, None),
                                      (True, None), ("n/a", None), (float("nan"), None),
                                      (float("inf"), None)])
def test_udr_num(raw, want):
    assert analyst._udr_num(raw) == want


# --- _held_udr_record ---------------------------------------------------------

def test_one_lot_ok():
    rec, goo = _record({"upside_downside_ratio": 1.8}, [_lot(10)], {10: _approval(3.2, 2.9)})
    assert rec["status"] == "ok"
    assert rec["udr_now"] == 1.8
    assert rec["open_lots"] == 1
    assert rec["first"]["udr"] == 3.2
    assert rec["first"]["udr_at_sizing"] == 2.9
    assert rec["first"]["approval_id"] == 10
    assert rec["first"]["action"] == "OPEN"
    assert rec["change_since_first"] == -1.4
    assert rec["last"] is None
    assert rec["change_since_last"] is None
    assert goo.call_args.args == ("NVDA",)


def test_first_and_last_lots_other_tickers_ignored():
    lots = [_lot(10), _lot(99, ticker="AMD"), _lot(11, action="ADD", day=10),
            _lot(12, action="ADD", day=13)]
    approvals = {10: _approval(2.4), 11: _approval(3.0), 12: _approval(4.5), 99: _approval(9.9)}
    rec, _ = _record({"upside_downside_ratio": 3.3}, lots, approvals)
    assert rec["status"] == "ok"
    assert rec["open_lots"] == 3
    assert rec["first"]["approval_id"] == 10
    assert rec["last"]["approval_id"] == 12
    assert rec["last"]["action"] == "ADD"
    assert rec["change_since_first"] == 0.9
    assert rec["change_since_last"] == -1.2


def test_ticker_match_ignores_case():
    rec, _ = _record({"upside_downside_ratio": 2.0}, [_lot(10, ticker="nvda")], {10: _approval(2.0)})
    assert rec["status"] == "ok"
    assert rec["change_since_first"] == 0.0


def test_no_open_lot():
    rec, _ = _record({"upside_downside_ratio": 2.0}, [_lot(99, ticker="AMD")], {})
    assert rec["status"] == "no_open_lot"
    assert rec["open_lots"] == 0
    assert rec["udr_now"] == 2.0
    assert rec["first"] is None


def test_lot_without_approval_is_no_entry_udr():
    rec, _ = _record({"upside_downside_ratio": 2.0}, [_lot(None)], {})
    assert rec["status"] == "no_entry_udr"
    assert rec["first"]["approval_id"] is None
    assert rec["first"]["udr"] is None
    assert rec["change_since_first"] is None


def test_approval_without_stated_udr_or_unread_is_no_entry_udr():
    rec, _ = _record({"upside_downside_ratio": 2.0}, [_lot(10)], {10: _approval(None)})
    assert rec["status"] == "no_entry_udr"
    rec2, _ = _record({"upside_downside_ratio": 2.0}, [_lot(10)], {})   # no approval row
    assert rec2["status"] == "no_entry_udr"


def test_reply_without_udr_is_no_udr_now():
    rec, _ = _record({"action": "HOLD"}, [_lot(10)], {10: _approval(3.0)})
    assert rec["status"] == "no_udr_now"
    assert rec["first"]["udr"] == 3.0
    assert rec["change_since_first"] is None
    rec2, _ = _record(None, [_lot(10)], {10: _approval(3.0)})
    assert rec2["status"] == "no_udr_now"


def test_last_lot_without_udr_keeps_first_change():
    lots = [_lot(10), _lot(11, action="ADD", day=10)]
    rec, _ = _record({"upside_downside_ratio": 2.5}, lots, {10: _approval(2.0), 11: _approval(None)})
    assert rec["status"] == "ok"
    assert rec["change_since_first"] == 0.5
    assert rec["change_since_last"] is None


def test_db_error_writes_error_and_never_raises():
    with patch("agents.analyst._held_udr_inputs", side_effect=RuntimeError("down")):
        rec = analyst._held_udr_record("NVDA", {"upside_downside_ratio": 2.0})
    assert rec["status"] == "error"
    assert rec["error"] == "RuntimeError"


def test_approval_read_error_writes_error():
    with patch("agents.analyst._held_udr_inputs", side_effect=ValueError("x")):
        rec = analyst._held_udr_record("NVDA", {"upside_downside_ratio": 2.0})
    assert rec["status"] == "error"
    assert rec["error"] == "ValueError"


def test_malformed_json_fields_are_tolerated():
    approvals = {10: {"analyst_json": "not a dict", "risk_json": {"udr_at_sizing": "x"}}}
    rec, _ = _record({"upside_downside_ratio": 2.0}, [_lot(10)], approvals)
    assert rec["status"] == "no_entry_udr"
    assert rec["first"]["udr_at_sizing"] is None


# --- wired into analyze ---------------------------------------------------------

def _provenance(candidate, held_udr=None, stop_row=None, udr=2.2):
    body = json.dumps({"action": "HOLD", "conviction": 6, "reasoning": "r", "sources": [],
                       "thesis_bucket": "Compounder", "upside_downside_ratio": udr})
    log_signal = MagicMock()
    rec = MagicMock(return_value=held_udr if held_udr is not None else {"status": "ok"})
    with ExitStack() as stack:
        for p in (patch("agents.analyst._call_ollama", return_value=body),
                  patch("knowledge_loader.load_thesis", return_value=""),
                  patch("knowledge_loader.load_philosophy", return_value=""),
                  patch("agents.chase_risk.compute_chase_risk", return_value=None),
                  patch("agents.price_action.compute_price_action", return_value=None),
                  patch("db.get_fundamentals", return_value={"market_cap": 1}),
                  patch("db.get_conviction_calibration", return_value=[]),
                  patch("db.log_signal", log_signal), patch("feed.emit"),
                  patch("agents.plans.observe", return_value=None),
                  patch("agents.crew._tighten_sizing_shadow", return_value={"n": 0}),
                  patch("agents.analyst._held_udr_record", rec),
                  patch("db.get_position_stop", return_value=stop_row)):
            stack.enter_context(p)
        analyst.analyze(candidate, situation_brief="b",
                        regime_packet={"regime": "Neutral", "score": 50, "reasoning": ""})
    return log_signal.call_args.kwargs["provenance"], rec


def test_held_verdict_carries_held_udr_with_basis():
    prov, rec = _provenance({"ticker": "MSFT", "role": "Compounder", "held": True})
    assert prov["held_udr"]["status"] == "ok"
    assert prov["held_udr"]["basis"] == ["held"]
    assert rec.call_args.args[0] == "MSFT"
    assert rec.call_args.args[1]["upside_downside_ratio"] == 2.2
    assert rec.call_args.args[2] == "b"                    # the situation brief, for its price


def test_stop_row_basis_also_records_it():
    prov, _ = _provenance({"ticker": "MSFT", "role": "Compounder"}, stop_row={"stop_price": 1.0})
    assert prov["held_udr"]["basis"] == ["stop_row"]


def test_unheld_verdict_has_no_held_udr_key():
    prov, rec = _provenance({"ticker": "MSFT", "role": "Compounder"})
    assert "held_udr" not in prov
    assert rec.call_count == 0


def test_real_record_failure_in_analyze_does_not_raise():
    body = json.dumps({"action": "HOLD", "conviction": 6, "reasoning": "r", "sources": [],
                       "thesis_bucket": "Compounder", "upside_downside_ratio": 2.2})
    log_signal = MagicMock()
    with ExitStack() as stack:
        for p in (patch("agents.analyst._call_ollama", return_value=body),
                  patch("knowledge_loader.load_thesis", return_value=""),
                  patch("knowledge_loader.load_philosophy", return_value=""),
                  patch("agents.chase_risk.compute_chase_risk", return_value=None),
                  patch("agents.price_action.compute_price_action", return_value=None),
                  patch("db.get_fundamentals", return_value={"market_cap": 1}),
                  patch("db.get_conviction_calibration", return_value=[]),
                  patch("db.log_signal", log_signal), patch("feed.emit"),
                  patch("agents.plans.observe", return_value=None),
                  patch("agents.crew._tighten_sizing_shadow", return_value={"n": 0}),
                  patch("agents.analyst._held_udr_inputs", side_effect=RuntimeError("down")),
                  patch("db.get_position_stop", return_value=None)):
            stack.enter_context(p)
        result = analyst.analyze({"ticker": "MSFT", "role": "Compounder", "held": True},
                                 situation_brief="b",
                                 regime_packet={"regime": "Neutral", "score": 50, "reasoning": ""})
    prov = log_signal.call_args.kwargs["provenance"]
    assert prov["held_udr"]["status"] == "error"
    assert prov["held_udr"]["error"] == "RuntimeError"
    assert result["action"] == "HOLD"


def test_route_rows_do_not_copy_it():
    from agents import crew
    assert "held_udr" in crew._VERDICT_ONLY_PROVENANCE


def test_template_shas_unchanged():
    assert analyst._template_shas() == {
        "prompt_template_sha": "20741dbf0d97", "brief_template_sha": "2d7efec589d0",
        "prompt_template_full_sha": "9ff2d21497b2", "brief_template_full_sha": "a994de527dcd",
        "prompt_db_queries_sha": "1ce9c6ccff32", "addon_template_sha": "ea7b89255103"}


# --- audit 2256 #6: components, code UDR now, the bounded read ------------------

def _approval_c(udr, up, down):
    return {"analyst_json": {"upside_downside_ratio": udr, "expected_return_pct": up,
                             "expected_downside_pct": down}, "risk_json": {}}


BRIEF = "Current Price: $100.00\n"


def test_brief_fixture_parses():
    from agents.plans import brief_price
    assert brief_price(BRIEF) == 100.0


def test_components_at_entry_and_now():
    lots = [_lot(10), _lot(11, action="ADD", day=10)]
    rec, _ = _record({"upside_downside_ratio": 2.0, "expected_return_pct": 30.0,
                      "expected_downside_pct": -15.0}, lots,
                     {10: _approval_c(4.77, 50.6, -10.6), 11: _approval_c(3.0, "24", None)})
    assert rec["components_now"] == {"expected_return_pct": 30.0, "expected_downside_pct": -15.0}
    assert (rec["first"]["expected_return_pct"], rec["first"]["expected_downside_pct"]) == (50.6, -10.6)
    assert (rec["last"]["expected_return_pct"], rec["last"]["expected_downside_pct"]) == (24.0, None)
    assert rec["status"] == "ok"


def test_components_missing_are_none():
    rec, _ = _record({"upside_downside_ratio": 2.0, "expected_return_pct": "n/a"}, [_lot(10)],
                     {10: _approval(3.0)})
    assert rec["components_now"] == {"expected_return_pct": None, "expected_downside_pct": None}
    assert rec["first"]["expected_return_pct"] is None


def test_code_udr_now_uses_t1_then_target():
    plan = {"id": 55, "revision": 37, "source": "analyst", "target_price": 160.0, "t1": 130.0}
    rec, _ = _record({"upside_downside_ratio": 2.0}, [_lot(10)], {10: _approval(3.0)},
                     plan=plan, stop_price=80.0, brief=BRIEF)
    c = rec["code_udr_now"]
    assert c["read"] == "ok" and c["level_source"] == "t1" and c["udr"] == 1.5     # 30 / 20
    assert (c["t1_vs_price_frac"], c["target_vs_price_frac"], c["stop_vs_price_frac"]) == (0.3, 0.6, -0.2)
    assert (rec["plan_id"], rec["plan_revision"]) == (55, 37)
    assert (c["plan_id"], c["plan_revision"], c["plan_source"]) == (55, 37, "analyst")
    rec, _ = _record({"upside_downside_ratio": 2.0}, [_lot(10)], {10: _approval(3.0)},
                     plan={**plan, "t1": None}, stop_price=80.0, brief=BRIEF)
    assert rec["code_udr_now"]["level_source"] == "target_price" and rec["code_udr_now"]["udr"] == 3.0


def test_code_udr_now_reads():
    f = analyst._code_udr_now
    plan = {"id": 1, "revision": 0, "source": "held_seed", "target_price": None, "t1": None}
    assert f(None, 80.0, plan)["read"] == "no_price"
    assert f(100.0, 80.0, None)["read"] == "no_plan"
    assert f(100.0, 80.0, plan)["read"] == "no_level"
    assert f(100.0, None, {**plan, "t1": 120.0})["read"] == "no_stop"
    assert f(100.0, 100.0, {**plan, "t1": 120.0})["read"] == "price_at_or_below_stop"
    below = f(100.0, 80.0, {**plan, "t1": 90.0})               # the price is past t1
    assert below["read"] == "ok" and below["udr"] == -0.5
    assert f(100.0, float("nan"), {**plan, "t1": 120.0})["read"] == "no_stop"


def test_code_udr_now_without_a_plan_keeps_plan_keys_none():
    rec, _ = _record({"upside_downside_ratio": 2.0}, [_lot(10)], {10: _approval(3.0)},
                     stop_price=80.0, brief=BRIEF)
    assert rec["code_udr_now"]["read"] == "no_plan"
    assert rec["plan_id"] is None and rec["plan_revision"] is None


def test_code_udr_now_is_recorded_without_an_open_lot():
    rec, _ = _record({"upside_downside_ratio": 2.0}, [], {},
                     plan={"id": 3, "revision": 1, "source": "analyst", "target_price": 150.0, "t1": None},
                     stop_price=90.0, brief=BRIEF)
    assert rec["status"] == "no_open_lot" and rec["code_udr_now"]["udr"] == 5.0


def test_a_plan_or_stop_read_error_is_noted_and_keeps_the_entry():
    inp = {**_inputs("NVDA", [_lot(10)], {10: _approval(3.0)}), "plan_error": "UndefinedColumn"}
    with patch("agents.analyst._held_udr_inputs", return_value=inp):
        rec = analyst._held_udr_record("NVDA", {"upside_downside_ratio": 2.0}, BRIEF)
    assert rec["status"] == "ok" and rec["first"]["udr"] == 3.0
    assert rec["code_udr_now"]["read"] == "error: UndefinedColumn" and rec["code_udr_now"]["udr"] is None


def test_no_price_or_dollar_value_in_the_record():
    plan = {"id": 55, "revision": 37, "source": "analyst", "target_price": 161.25, "t1": 133.75}
    rec, _ = _record({"upside_downside_ratio": 2.0}, [_lot(10)], {10: _approval(3.0)},
                     plan=plan, stop_price=81.5, brief=BRIEF)
    text = json.dumps(rec, default=str)
    for v in ("161.25", "133.75", "81.5", "100.0"):
        assert v not in text, v


class _Cur:
    def __init__(self, log, results, fail=()):
        self.log, self.results, self.fail = log, results, fail
        self._last = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        self.log.append((sql, params))
        key = sql.split()[0] if not sql.startswith("SELECT") else sql.split(" FROM ")[1].split()[0]
        if key in self.fail:
            raise RuntimeError(key)
        self._last = self.results.get(key)

    def fetchall(self):
        return self._last or []

    def fetchone(self):
        return (self._last or [None])[0]


class _Conn:
    def __init__(self, cur):
        self.cur, self.rolled_back = cur, 0

    def cursor(self):
        return self.cur

    def rollback(self):
        self.rolled_back += 1


def _read(results, fail=()):
    log = []
    conn = _Conn(_Cur(log, results, fail))
    put = MagicMock()
    with patch("db._get_conn", return_value=conn), patch("db._put_conn", put):
        try:
            out, err = analyst._held_udr_inputs("NVDA"), None
        except Exception as e:
            out, err = None, e
    return out, err, log, conn, put


ROWS = {"trade_outcomes": [(10, "NVDA", "OPEN", "d1"), (11, "NVDA", "ADD", "d2"), (12, "NVDA", "ADD", "d3")],
        "pending_approvals": [(10, {"upside_downside_ratio": 3.0}, {}), (12, {}, {})],
        "trade_plans": [(55, 37, "analyst", 160.0, 130.0)],
        "position_stops": [(80.0,)]}


def test_bounded_read_sets_the_timeout_first_and_rolls_back():
    out, err, log, conn, put = _read(ROWS)
    assert err is None
    assert log[0] == ("SET LOCAL statement_timeout = %s", (3000,))
    assert "UPPER(ticker)=%s" in log[1][0] and log[1][1][1] == "NVDA"
    assert log[2][1] == ([10, 12],)                         # first and last lot only
    assert [lot["approval_id"] for lot in out["lots"]] == [10, 11, 12]
    assert set(out["approvals"]) == {10, 12}
    assert out["plan"] == {"id": 55, "revision": 37, "source": "analyst", "target_price": 160.0, "t1": 130.0}
    assert out["stop_price"] == 80.0
    assert conn.rolled_back == 1 and put.call_count == 1
    assert not any(sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE")) for sql, _ in log)


def test_bounded_read_plan_failure_is_noted_in_a_savepoint():
    out, err, log, conn, _ = _read(ROWS, fail=("trade_plans",))
    assert err is None and out["plan"] is None and out["plan_error"] == "RuntimeError"
    assert out["stop_price"] == 80.0                        # the stop read still ran
    assert ("ROLLBACK TO SAVEPOINT held_udr_read", None) in log


def test_bounded_read_lot_failure_raises_and_still_returns_the_conn():
    out, err, log, conn, put = _read(ROWS, fail=("trade_outcomes",))
    assert isinstance(err, RuntimeError) and conn.rolled_back == 1 and put.call_count == 1


def test_no_open_lot_skips_the_approval_read():
    out, err, log, *_ = _read({**ROWS, "trade_outcomes": []})
    assert out["lots"] == [] and not any("pending_approvals" in sql for sql, _ in log)
