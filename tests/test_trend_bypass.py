"""The trend-rule bypass (agents/trend_bypass.py, config.TREND_BYPASS_MODE):
a buy a trend rule stops goes on only in "enforce" with every business check
passed; a missing, failed or old read leaves the rule in force. Synthetic
data only."""
import copy
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

import config
from agents import crew, trend_bypass as tb

NOW = datetime(2026, 12, 28, 15, 0, tzinfo=timezone.utc)
CFG = {"min_conviction": 7, "min_sales_growth": 0.10, "max_estimate_cut_pct": 2.0,
       "lookback_days": 30, "red_flag_days": 10, "rebuy_days": 7, "max_data_age_days": 5}


def _est(q1, q2, dates=("2027-01-31", "2027-04-30")):
    return {"0q": {"avg": q1, "end_date": dates[0]}, "+1q": {"avg": q2, "end_date": dates[1]}}


def _inputs(**over):
    d = {"consensus": {"fetched_at": NOW - timedelta(days=3), "eps_estimate": _est(2.9, 3.3),
                       "revenue_estimate": _est(130e9, 147e9),
                       "eps_history": [{"quarter": "2026-07-31", "surprisePercent": -0.5},
                                       {"quarter": "2026-10-31", "surprisePercent": 0.08}]},
         "consensus_base": {"fetched_at": NOW - timedelta(days=31), "eps_estimate": _est(2.7, 3.3),
                            "revenue_estimate": _est(125e9, 147.5e9)},
         "fundamentals": {"recorded_at": NOW - timedelta(days=3), "revenue_growth_yoy": 1.03,
                          "market_cap": 3.4e12},
         "titles": ["Acme shares fall as CEO resigns after affair", "Acme CEO faces a hearing"],
         "news_newest_at": NOW - timedelta(hours=1), "recent_buy": False}
    d = copy.deepcopy(d)
    d.update(over)
    return d


def _decide(conviction=7, **over):
    return tb.decide(_inputs(**over), conviction, NOW, CFG)


class TestDecide:
    def test_a_fall_with_the_business_intact_passes(self):
        out = _decide()
        assert out["allowed"] is True and out["failed"] == []
        assert set(out["checks"]) == {"conviction", "sales_growth", "fundamentals", "last_quarter",
                                      "sales_estimate", "eps_estimate", "no_red_flag", "no_recent_buy"}

    @pytest.mark.parametrize("conviction", [6, 6.9, None, "x", True])
    def test_conviction_below_the_bar_or_unreadable_fails(self, conviction):
        assert _decide(conviction)["failed"] == ["conviction"]

    @pytest.mark.parametrize("growth,ok", [(0.10, True), (0.099, False), (-0.2, False), (None, False),
                                           (float("nan"), False)])
    def test_sales_growth(self, growth, ok):
        out = _decide(fundamentals={"recorded_at": NOW - timedelta(days=1), "revenue_growth_yoy": growth,
                                    "market_cap": 1e9})
        assert out["allowed"] is ok and out["failed"] == ([] if ok else ["sales_growth"])

    def test_the_newest_quarter_decides_the_surprise(self):
        inp = _inputs()
        inp["consensus"]["eps_history"][1]["surprisePercent"] = -0.01
        assert tb.decide(inp, 7, NOW, CFG)["failed"] == ["last_quarter"]
        inp["consensus"]["eps_history"] = []
        assert tb.decide(inp, 7, NOW, CFG)["failed"] == ["last_quarter"]

    @pytest.mark.parametrize("now_value,ok", [(98.0, True), (97.9, False), (150.0, True)])
    @pytest.mark.parametrize("near", [True, False])
    def test_estimate_cut_limit_on_either_quarter(self, now_value, ok, near):
        inp = _inputs()
        inp["consensus"]["revenue_estimate"] = _est(now_value, 130.0) if near else _est(130.0, now_value)
        inp["consensus_base"]["revenue_estimate"] = _est(100.0, 100.0)
        out = tb.decide(inp, 7, NOW, CFG)
        assert out["failed"] == ([] if ok else ["sales_estimate"])
        if not ok:
            assert out["checks"]["sales_estimate"]["quarter"] == ("2027-01-31" if near else "2027-04-30")

    def test_a_missing_market_cap_fails(self):
        for cap in (None, 0, float("nan")):
            assert _decide(fundamentals={"recorded_at": NOW, "revenue_growth_yoy": 1.0,
                                         "market_cap": cap})["failed"] == ["fundamentals"]

    def test_after_a_report_the_quarters_roll_and_the_common_one_is_compared(self):
        ch = tb.estimate_change(_est(3.0, 9.9, ("2027-04-30", "2027-07-31")), _est(2.7, 3.3))
        assert ch == {"quarter": "2027-04-30", "change_pct": pytest.approx(-9.09), "quarters": 1}
        assert tb.estimate_change(_est(1, 1, ("2028-01-31", "2028-04-30")), _est(1, 1)) is None

    def test_a_loss_estimate_is_judged_on_its_size(self):
        assert tb.estimate_change(_est(1, -1.1), _est(1, -1.0))["change_pct"] == -10.0
        assert tb.estimate_change(_est(-0.9, -0.9), _est(-1.0, -1.0))["change_pct"] == 10.0
        assert tb.estimate_change(_est(1, 1.0), _est(1, 0.0)) is None

    @pytest.mark.parametrize("days", [13, 46])
    def test_a_baseline_too_young_or_too_old_fails(self, days):
        inp = _inputs()
        inp["consensus_base"]["fetched_at"] = NOW - timedelta(days=days)
        assert tb.decide(inp, 7, NOW, CFG)["failed"] == ["sales_estimate", "eps_estimate"]

    def test_old_data_fails(self):
        inp = _inputs()
        inp["consensus"]["fetched_at"] = NOW - timedelta(days=5, hours=1)
        inp["fundamentals"]["recorded_at"] = NOW - timedelta(days=6)
        assert tb.decide(inp, 7, NOW, CFG)["failed"] == ["sales_growth", "last_quarter", "sales_estimate",
                                                        "eps_estimate"]

    def test_red_flag_headline_or_unread_headlines_fail(self):
        out = _decide(titles=["Nvidia says quarterly earnings filing will be delayed - CNBC"])
        assert out["failed"] == ["no_red_flag"] and out["checks"]["no_red_flag"]["value"] == ["late_filing"]
        assert _decide(titles=None)["failed"] == ["no_red_flag"]
        assert _decide(titles=[])["failed"] == ["no_red_flag"]

    @pytest.mark.parametrize("newest", [None, NOW - timedelta(days=1, minutes=5)])
    def test_headlines_that_stopped_arriving_fail(self, newest):
        assert _decide(news_newest_at=newest)["failed"] == ["no_red_flag"]

    def test_recent_buy_or_unread_fails(self):
        assert _decide(recent_buy=True)["failed"] == ["no_recent_buy"]
        inp = _inputs()
        del inp["recent_buy"]
        assert tb.decide(inp, 7, NOW, CFG)["failed"] == ["no_recent_buy"]

    def test_nothing_stored_fails_every_data_check(self):
        out = tb.decide({}, 9, NOW, CFG)
        assert out["allowed"] is False
        assert out["failed"] == ["sales_growth", "fundamentals", "last_quarter", "sales_estimate",
                                 "eps_estimate", "no_red_flag", "no_recent_buy"]


def _evaluate(mode, inputs=None, prior=None, conviction=7, side=None):
    with patch.object(config, "TREND_BYPASS_MODE", mode), \
         patch("db.get_trend_bypass_inputs", return_value=inputs or _inputs(), side_effect=side) as gi, \
         patch("db.get_last_executed_approval", return_value=prior) as gp:
        return tb.evaluate("NVDA", conviction, "entry_gate", now=NOW), gi, gp


class TestEvaluate:
    def test_off_reads_nothing(self):
        rec, gi, gp = _evaluate("off")
        assert rec is None and not gi.called and not gp.called

    def test_shadow_records_but_never_applies(self):
        rec, gi, _ = _evaluate("shadow")
        assert (rec["allowed"], rec["applied"], rec["mode"]) == (True, False, "shadow")
        assert gi.call_args.kwargs == {"base_before": NOW - timedelta(days=30),
                                       "titles_since": NOW - timedelta(days=10)}

    def test_enforce_applies_only_when_allowed(self):
        assert _evaluate("enforce")[0]["applied"] is True
        assert _evaluate("enforce", conviction=6)[0]["applied"] is False
        rec, _, gp = _evaluate("enforce", prior={"conviction": 7})
        assert rec["applied"] is False and rec["failed"] == ["no_recent_buy"]
        assert gp.call_args.args == ("NVDA", 168) and gp.call_args.kwargs == {"strict": True}

    def test_a_failed_read_keeps_the_rule(self):
        rec = _evaluate("enforce", side=RuntimeError("db down"))[0]
        assert (rec["allowed"], rec["applied"], rec["error"]) == (False, False, "RuntimeError")

    def test_an_unknown_mode_reads_as_shadow(self):
        assert _evaluate("on")[0]["applied"] is False


def _trend():
    return {"read": "ok", "bar_age_days": 1, "below_sma50": True, "below_sma200": True,
            "pct_vs_sma50": -20.0, "pct_vs_sma200": -30.0}


def _result():
    return {"ticker": "NVDA", "action": "ADD", "conviction": 7, "thesis_bucket": "Compounder",
            "reasoning": "r", "pass_to_risk": True, "provenance": {}}


def _gate(rec, stop=None, row_extra=None):
    with patch.object(tb, "evaluate", return_value=rec) as ev, patch.object(tb, "log_row") as lr, \
         patch("db.log_signal") as ls, patch.object(crew, "_would_be_sizing_record", return_value=None), \
         patch.object(crew, "_entry_gate_reclaim_record"):
        out = crew._entry_gate("NVDA", _result(), stop, _trend(), row_extra=row_extra)
    return out, [c for c in ls.call_args_list if c[0][1] == "ENTRY_GATE_BLOCKED"], ev, lr


@pytest.mark.switches(STOPOUT_REENTRY_GATE_DAYS=10, ENTRY_TREND_GATE_ENABLED=True,
                      ENTRY_TREND_GATE_MARKET_TICKER="")
class TestEntryGate:
    PASS = {"rule": "entry_gate", "allowed": True, "applied": True, "failed": []}
    SHADOW = {"rule": "entry_gate", "allowed": True, "applied": False, "failed": []}

    def test_applied_lets_the_buy_on_and_marks_later_rows(self):
        rx = {}
        out, rows, ev, lr = _gate(self.PASS, row_extra=rx)
        assert out is False and rows == [] and rx["trend_bypass"] is self.PASS
        assert ev.call_args.args == ("NVDA", 7, "entry_gate") and lr.called

    def test_shadow_still_blocks_and_records(self):
        rx = {}
        out, rows, _, _ = _gate(self.SHADOW, row_extra=rx)
        assert out is True and len(rows) == 1 and "trend_bypass" not in rx
        gate = rows[0].kwargs["decision"]["entry_gate"]["trend"]
        assert gate["blocked"] is True and gate["bypass"] == self.SHADOW

    def test_off_blocks_with_no_record(self):
        out, rows, _, lr = _gate(None)
        assert out is True and "bypass" not in rows[0].kwargs["decision"]["entry_gate"]["trend"]
        assert not lr.called

    def test_the_stop_out_gate_is_not_bypassed(self):
        stop = {"read": "ok", "hours_since": 20.0, "exit_at": "2026-12-27T00:00:00+00:00"}
        out, rows, _, _ = _gate(self.PASS, stop=stop)
        gate = rows[0].kwargs["decision"]["entry_gate"]
        assert out is True and gate["stopout"]["blocked"] is True and gate["trend"]["blocked"] is False

    def test_not_asked_when_the_trend_rule_does_not_fire(self):
        with patch.object(tb, "evaluate") as ev, patch("db.log_signal"):
            assert crew._entry_gate("NVDA", _result(), None, {**_trend(), "below_sma200": False}) is False
        assert not ev.called


class TestTemplate:
    FAIL = {"pass": False, "criteria": {}, "reasoning": "Failed 1/8 Trend Template criteria: price_above_50dma."}

    def _run(self, rec, fundamentals=None):
        import test_analyst_trend_template as t
        deps = t._mock_analyze_deps
        if fundamentals is not None:
            def deps(resp, _d=t._mock_analyze_deps):
                return [*_d(resp)[:6], patch("db.get_fundamentals", return_value=fundamentals), *_d(resp)[7:]]
        with patch.object(tb, "evaluate", return_value=rec) as ev, patch.object(tb, "log_row"), \
             patch.object(t, "_mock_analyze_deps", deps):
            return t._run(t._CANDIDATE, t._response("OPEN"), self.FAIL), ev

    def test_a_conviction_capped_after_the_bypass_revokes_it(self):
        applied = {"applied": True, "allowed": True, "failed": []}
        out, ev = self._run(applied, fundamentals={"market_cap": None})
        assert ev.call_args.args[1] == 8 and out["conviction"] == 6
        assert out["action"] == "WATCH" and out["pass_to_risk"] is False

    def test_applied_keeps_the_open_and_the_failed_check_on_record(self):
        out, ev = self._run({"applied": True, "allowed": True, "failed": []})
        assert out["action"] == "OPEN" and out["trend_template"]["pass"] is False
        assert ev.call_args.args == ("NVDA", 8, "trend_template")

    @pytest.mark.parametrize("rec", [None, {"applied": False, "allowed": True, "failed": []}])
    def test_shadow_or_off_downgrades_as_before(self, rec):
        out, _ = self._run(rec)
        assert out["action"] == "WATCH" and out["pass_to_risk"] is False


def test_ships_in_a_mode_that_changes_no_trade():
    """The value in config.py itself, not the test default."""
    import re
    from pathlib import Path
    src = (Path(config.__file__)).read_text()
    assert re.search(r'^TREND_BYPASS_MODE = "(off|shadow)"$', src, re.M)
