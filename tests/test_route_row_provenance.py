"""Routing rows carry the verdict's model and provenance (SEF run 13)."""
from unittest.mock import patch

import pytest

from agents import crew


def test_route_exit_row_has_verdict_provenance():
    prov = {"code_sha": "abc", "model": "qwen-test", "prompt_sha": "p1"}
    result = {"ticker": "META", "action": "OPEN", "conviction": 6, "provenance": prov}
    with patch("db.log_signal") as log_signal:
        crew._log_route_exit("META", "ROUTE_ZERO_SHARES", result, "c6 < micro floor 7")
    args, kw = log_signal.call_args
    assert args[:2] == ("META", "ROUTE_ZERO_SHARES") and args[2] == 0.6
    assert kw["model"] == "qwen-test" and kw["provenance"] == prov
    assert kw["decision"] == {"route_exit": "ROUTE_ZERO_SHARES", "verdict_action": "OPEN",
                              "verdict_conviction": 6}


def test_route_exit_without_provenance_still_logs():
    with patch("db.log_signal") as log_signal:
        crew._log_route_exit("META", "ROUTE_NO_PRICE", {"conviction": 7}, "no price")
    assert log_signal.call_args.kwargs["provenance"] is None


def test_code_mixed_flags_a_pull_without_restart():
    """Professor M75: HEAD on disk differs from the HEAD read at import."""
    from unittest.mock import patch
    from agents import analyst
    analyst._DISK_CHECK.update(at=0.0, value=None)
    with patch.dict(analyst._CODE_SHA, {"code_sha": "aaa111", "head_sha": "aaa111"}), \
         patch.object(analyst, "_git_code_sha",
                      return_value={"code_sha": "bbb222", "head_sha": "ccc333"}):
        v = analyst._code_mixed_check()
    assert v["code_mixed"] is True and v["disk_code_sha"] == "bbb222"
    analyst._DISK_CHECK.update(at=0.0, value=None)
    # log-only pull: HEAD moved, code_sha didn't (M75 b)
    with patch.dict(analyst._CODE_SHA, {"code_sha": "aaa111", "head_sha": "aaa111"}), \
         patch.object(analyst, "_git_code_sha",
                      return_value={"code_sha": "aaa111", "head_sha": "ddd444"}):
        assert analyst._code_mixed_check()["code_mixed"] is False
    analyst._DISK_CHECK.update(at=0.0, value=None)
    # hot edit: -dirty appears (M75 c)
    with patch.dict(analyst._CODE_SHA, {"code_sha": "aaa111", "head_sha": "aaa111"}), \
         patch.object(analyst, "_git_code_sha",
                      return_value={"code_sha": "aaa111-dirty", "head_sha": "aaa111-dirty"}):
        assert analyst._code_mixed_check()["code_mixed"] is True
    analyst._DISK_CHECK.update(at=0.0, value=None)


def test_missing_model_digest_is_retried():
    """Professor M77: a failed first lookup no longer sticks for the process."""
    from unittest.mock import MagicMock, patch
    from agents import analyst
    saved = analyst._PROVENANCE_STATIC, dict(analyst._OLLAMA_ID)
    analyst._PROVENANCE_STATIC = {"code_sha": "x", "model_digest": None}
    analyst._OLLAMA_ID.update(at=0.0, value=None)
    try:
        bad, resp = MagicMock(), MagicMock()
        bad.json.side_effect = ValueError("still loading")
        resp.json.return_value = {"models": [{"name": analyst.ANALYST_MODEL, "digest": "abcdef1234567890"}]}
        with patch.object(analyst.requests, "get", return_value=bad), \
             patch.object(analyst.requests, "post", return_value=bad), \
             patch.object(analyst, "_code_mixed_check", return_value={}):
            assert analyst._provenance("p")["model_digest"] is None
        # A failure is cached for _OLLAMA_ID_FAIL_TTL_S, then retried.
        analyst._OLLAMA_ID["at"] -= analyst._OLLAMA_ID_FAIL_TTL_S + 1
        with patch.object(analyst.requests, "get", return_value=resp), \
             patch.object(analyst.requests, "post", return_value=bad), \
             patch.object(analyst, "_code_mixed_check", return_value={}):
            assert analyst._provenance("p")["model_digest"] == "abcdef123456"
    finally:
        analyst._PROVENANCE_STATIC = saved[0]
        analyst._OLLAMA_ID.update(saved[1])


def test_regime_fallback_filter_follows_the_flag(monkeypatch):
    """A0853-1: default unchanged; with REGIME_OVERALL_ONLY only overall rows."""
    from unittest.mock import MagicMock, patch
    import config
    import db
    for flag, expect in ((False, False), (True, True)):
        monkeypatch.setattr(config, "REGIME_OVERALL_ONLY", flag)
        cur = MagicMock()
        cur.fetchone.return_value = None
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cur
        with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
            db.get_latest_regime()
        assert ("regime_type = 'overall'" in cur.execute.call_args[0][0]) is expect


def test_scan_summary_names_the_regime_row_and_last_bar():
    """A0853-1 / A1053-2: the scan line says which regime row it used and
    which day's bar was last scored."""
    import tasks
    line = tasks._scan_summary({"regime": "Risk-Off", "score": 36.0,
                                "regime_source": "gics_sector:XLK",
                                "timestamp": "2026-10-29 13:31:18",
                                "signals": {"last_bar_date": "2026-10-29"}}, [])
    assert "regime source gics_sector:XLK @ 2026-10-29 13:31:18" in line
    assert "last bar 2026-10-29" in line


def test_latest_regime_reports_its_source():
    from datetime import datetime
    from unittest.mock import MagicMock, patch
    import db
    for typ, etf, want in (("gics_sector", "XLK", "gics_sector:XLK"), (None, None, "overall"),
                           ("overall", None, "overall")):
        cur = MagicMock()
        cur.fetchone.return_value = ("Risk-Off", 36, 0.6, {}, {}, "r", datetime(2026, 10, 29), typ, etf)
        conn = MagicMock()
        conn.cursor.return_value.__enter__.return_value = cur
        with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
            assert db.get_latest_regime()["regime_source"] == want


def test_knowledge_coverage_lists_cut_headings_and_matches_the_prompt_caps():
    """A1053-1: record which headings the prefix cut drops; the caps must stay
    equal to the slices in _build_prompt."""
    import inspect
    from agents import analyst
    src = inspect.getsource(analyst._build_prompt)
    assert f"thesis_text[:{analyst._THESIS_CAP}]" in src
    assert f"philosophy_text[:{analyst._PHILOSOPHY_CAP}]" in src
    philosophy = "# P\n" + "x" * 4600 + "\n### When to Exit\nrules\n"
    cov = analyst._knowledge_coverage("ZZZZ", "## T\nshort", philosophy)
    assert cov["philosophy"]["cut_headings"] == ["When to Exit"]
    assert cov["philosophy"]["cap_kept"] == 4500 and cov["thesis"]["cut_headings"] == []


def test_fundamentals_history_keeps_revision_fields_and_falls_back():
    """A1253-3: the new columns are written; before migration 60 the old
    insert still runs."""
    from unittest.mock import MagicMock, patch
    import db
    metrics = {"forward_pe": 30.0, "forward_eps": 12.5, "target_mean_price": 600.0,
               "shares_outstanding": 7.4e9, "net_cash": 5e10}
    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
        db.log_fundamentals_history("MSFT", metrics)
    sql, params = cur.execute.call_args[0]
    assert "target_mean_price" in sql and 600.0 in params and 12.5 in params
    cur.execute.side_effect = [Exception("column does not exist"), None]
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
        db.log_fundamentals_history("MSFT", metrics)
    assert "target_mean_price" not in cur.execute.call_args[0][0]


def test_decision_inputs_record_regime_row_and_implied_growth():
    """C25 / A1253-2: provenance names the regime row used and the reverse-DCF
    numbers, after the call."""
    from unittest.mock import patch
    from agents import analyst
    rp = {"regime": "Risk-Off", "score": 36.0, "regime_source": "gics_sector:XLK",
          "timestamp": "2026-10-29 13:31:18", "signals": {"last_bar_date": "2026-10-29"}}
    with patch("db.get_trade_ladder", return_value={"implied_growth_rate": 0.18,
                                                    "growth_gap_vs_actual": 0.04,
                                                    "growth_assumption_flag": "STRETCHED",
                                                    "computed_at": "2026-10-28 22:00"}):
        rec = analyst._decision_inputs_record("MSFT", rp)
    assert rec["regime_used"] == {"label": "Risk-Off", "score": 36.0, "source": "gics_sector:XLK",
                                  "timestamp": "2026-10-29 13:31:18", "last_bar_date": "2026-10-29",
                                  "vix_regime": None, "vix_live": None, "vix_live_at": rec["regime_used"]["vix_live_at"],
                                  "vix_gap": None, "vix_live_status": "no_cache",
                                  "regime_missing_inputs": "absent", "vix_gap_reason": "both_missing"}
    assert rec["implied_growth"]["implied_growth_rate"] == 0.18
    assert rec["implied_growth"]["as_of"] == "2026-10-28 22:00"


def test_ollama_call_keeps_token_counts():
    """C26: prompt_eval_count etc. are kept for provenance; a full context warns."""
    from unittest.mock import MagicMock, patch
    from agents import analyst
    resp = MagicMock()
    resp.json.return_value = {"response": "{}", "prompt_eval_count": 8190, "eval_count": 900,
                              "done_reason": "stop", "total_duration": 9.1e10}
    resp.json.return_value["done_reason"] = "length"
    with patch("agents.analyst.requests.post", return_value=resp), \
         patch.object(analyst.log, "warning") as warn:
        assert analyst._call_ollama("p", num_ctx=8192) == "{}"
    assert analyst._LAST_CALL_STATS["prompt_eval_count"] == 8190
    assert analyst._LAST_CALL_STATS["num_ctx"] == 8192
    assert "num_predict" in warn.call_args[0][0]
    # A failed call clears the previous counts.
    import requests
    with patch("agents.analyst.requests.post", side_effect=requests.exceptions.Timeout()):
        assert analyst._call_ollama("p") is None
    assert analyst._LAST_CALL_STATS == {}


def test_knowledge_coverage_from_the_final_prompt():
    """M82: a heading trimmed after the cap (absent from the prompt) counts as cut."""
    from agents import analyst
    philosophy = "# P\nintro\n## Compounders\nx\n"
    cov = analyst._knowledge_coverage("ZZZZ", "## T\nshort", philosophy, prompt="# P\nintro\n## T")
    assert cov["philosophy"]["cut_headings"] == ["Compounders"]
    assert cov["thesis"]["cut_headings"] == []


def test_scanner_candidate_row_carries_regime_detail_with_fallback():
    """C25 part 2: the row records the regime row used; before migration 61
    the old insert still runs."""
    from unittest.mock import MagicMock, patch
    import db
    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    kw = dict(ticker="MSFT", scan_type="daily", composite_score=65, technical_score=25,
              momentum_score=15, catalyst_score=0, thesis_alignment_score=25, priority="LOW",
              catalyst_detail="", passed_to_analyst=False, regime_at_scan="Risk-Off",
              regime_detail={"source": "gics_sector:XLK", "threshold": 80})
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
        db.log_scanner_candidate(**kw)
    assert "regime_detail" in cur.execute.call_args[0][0]
    cur.execute.side_effect = [Exception("column does not exist"), None]
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
        db.log_scanner_candidate(**kw)
    assert "regime_detail" not in cur.execute.call_args[0][0]


def test_salvaged_action_is_not_routed():
    """A1453-6: an EXIT regex-pulled from broken JSON becomes a stub."""
    from unittest.mock import patch
    from agents import analyst
    broken = '{"action": "EXIT", "conviction": 2, "reasoning": "x" oops'
    assert analyst._extract_json(broken)["_salvaged"] is True
    with patch("agents.analyst._call_ollama", return_value=broken), \
         patch("agents.analyst._stub_recommendation", return_value={"stub": True}) as stub, \
         patch("knowledge_loader.load_thesis", return_value=""), \
         patch("knowledge_loader.load_philosophy", return_value=""):
        out = analyst.analyze({"ticker": "NVDA"}, situation_brief="b",
                              regime_packet={"regime": "Neutral", "score": 50, "reasoning": ""})
    assert out == {"stub": True}
    assert "salvaged" in stub.call_args[0][1]


def test_stored_prompt_has_no_account_dollars():
    """A1453-3: account dollar figures are redacted in the stored copy; prices stay."""
    from agents import analyst
    p = ("=== CURRENT PORTFOLIO ===\n  NVDA        1 shares | Entry: $180.10 | Current: $195.44 | "
         "P&L: +8.5% | Value: $195\n=== ACCOUNT STATE ===\nPortfolio Value: $1,234.56\n"
         "Cash Available:  $1,000.00\nBuying Power:    $2,000.00")
    out = analyst.redact_account_figures(p)
    assert "1,234" not in out and "1,000.00" not in out and "2,000" not in out and "Value: $195" not in out
    assert "Entry: $180.10" in out and "Current: $195.44" in out
    assert out.count("$[REDACTED]") == 4


def test_trigger_record_and_every_analyze_call_passes_one():
    """A1653-2: each verdict records what triggered it; every analyze() call
    site passes a trigger (log-only, never in the prompt)."""
    import inspect
    import re
    from agents import analyst, crew
    rec = analyst.trigger_record("event", {"source": "analyst_ratings", "type": "pt_raise",
                                           "title": "Stifel raises MSFT", "url": "u",
                                           "timestamp": "2026-10-29T11:02"})
    assert rec == {"path": "event", "source": "analyst_ratings", "type": "pt_raise",
                   "title": "Stifel raises MSFT", "url": "u", "published_at": "2026-10-29T11:02",
                   "actual_form": None,
                   "event_time": "2026-10-29T11:02", "event_time_source": "timestamp", "title_tone": "pos",
                   "title_tone_sha": __import__("agents.screener", fromlist=["TONE_SHA"]).TONE_SHA}
    assert "trigger" not in inspect.getsource(analyst._build_prompt)
    for mod in (analyst, crew):
        src = inspect.getsource(mod)
        calls = re.findall(r"\banalyze\(candidate[^)]*\)", src, re.S)
        assert calls and all("trigger=" in c for c in calls), mod.__name__


def test_buy_stop_record_clears_trail_params_and_target_flag():
    """A1653-4: an ADD (or re-entry) replaces a trail with a fixed stop; the
    record must not keep stale trail params or a taken profit target."""
    from unittest.mock import MagicMock, patch
    import db
    cur = MagicMock()
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
        db.upsert_position_stop("NVDA", 180.0, 160.0, "atr", "Accelerator", 7)
    sql = next(c[0][0] for c in cur.execute.call_args_list if "INSERT INTO position_stops" in c[0][0])
    for frag in ("trail_amount      = NULL", "trail_percent     = NULL", "profit_target_taken = FALSE"):
        assert frag in sql


def test_philosophy_excerpt_keeps_exit_cash_and_own_bucket():
    """Luke D10 (10-29): section-aware philosophy, not a 2,000-char prefix."""
    from pathlib import Path
    from agents.analyst import _philosophy_sections
    text = (Path(__file__).resolve().parent.parent / "knowledge" / "portfolio_philosophy.md").read_text()
    out = _philosophy_sections(text, "Moonshot")
    assert "### When to Exit Despite Thesis" in out and "### Cash Management" in out
    assert "### Moonshots" in out and "### Compounders" not in out
    assert len(out) <= 4500
    assert _philosophy_sections("no headings here", "Moonshot") == "no headings here"


def test_rule_shadows_record_recent_exit_missing_earnings_and_average_down():
    """Luke D13-D15 (10-29): log-only rule checks on OPEN/ADD verdicts."""
    from datetime import datetime, timedelta, timezone
    from unittest.mock import patch
    from agents.analyst import _rule_shadows
    sold = {"timestamp": datetime.now(timezone.utc) - timedelta(days=3), "reason": "Protective stop filled"}
    stop = {"entry_price": 20.0, "stop_price": 15.0, "thesis_bucket": "Moonshot"}
    with patch("db.last_sell_trade", return_value=sold), patch("db.get_next_earnings_row", return_value=None), \
         patch("db.get_position_stop", return_value=stop):
        r = _rule_shadows("QBTS", "ADD", "Current Price: $18.00")
    assert r == {"recent_exit_days": 3, "recent_exit_reason": "Protective stop filled",
                 "earnings_date_missing": True, "average_down_moonshot": True}
    assert _rule_shadows("QBTS", "HOLD", "") is None


def test_conviction_distribution_from_token_logprobs():
    """SEF research R5 (10-29): log-only expected conviction from the same call."""
    import math
    from agents.analyst import _conviction_distribution
    lp = lambda p: math.log(p)
    toks = [{"token": ' "'}, {"token": "conv"}, {"token": "iction"}, {"token": '":'},
            {"token": " ", "top_logprobs": [{"token": " ", "logprob": lp(0.9)}]},
            {"token": "6", "top_logprobs": [{"token": "6", "logprob": lp(0.6)},
                                            {"token": "7", "logprob": lp(0.3)},
                                            {"token": "5", "logprob": lp(0.1)}]},
            {"token": "}"}]
    d = _conviction_distribution(toks)
    assert d["chosen"] == "6" and abs(d["expected"] - 6.2) < 1e-6 and d["p_ge7"] == 0.3
    assert _conviction_distribution(None) is None
    assert _conviction_distribution([{"token": '"reasoning": "cut off'}]) is None


def test_trim_shadow_flags_a_fully_priced_holding():
    """Audit A0100-3: held, HOLD, UDR below 1 three reviews running."""
    from unittest.mock import patch
    from agents.analyst import _trim_shadow
    with patch("db.get_position_stop", return_value={"entry_price": 100.0}), \
         patch("db.recent_model_udrs", return_value=[0.8, 0.6]), \
         patch("db.get_active_plan", return_value=None):
        r = _trim_shadow("NVDA", "HOLD", {"upside_downside_ratio": 0.7}, "Current Price: $200.00")
    assert r["udr_below_1_streak"] == 3 and r["would_trim_review"] is True
    with patch("db.get_position_stop", return_value={"entry_price": 100.0}), \
         patch("db.recent_model_udrs", return_value=[1.4, 0.6]), \
         patch("db.get_active_plan", return_value={"target_price": 190.0}):
        r = _trim_shadow("NVDA", "HOLD", {"upside_downside_ratio": 0.7}, "Current Price: $200.00")
    assert r["udr_below_1_streak"] == 1 and r["at_plan_target"] and r["would_trim_review"]
    assert _trim_shadow("NVDA", "OPEN", {}, "") is None


def test_nan_in_a_verdict_does_not_lose_the_row():
    """Professor M106: jsonb rejects NaN; it is stored as null instead."""
    import json
    import db
    clean = db._finite_json({"a": float("nan"), "b": [1.0, float("inf")], "c": {"d": 2.5}})
    assert clean == {"a": None, "b": [1.0, None], "c": {"d": 2.5}}
    json.dumps(clean, allow_nan=False)


def test_log_signal_writes_null_for_nan_and_counts_it():
    """Professor run 16 follow-up: through log_signal itself, not only the helper."""
    import json
    from unittest.mock import MagicMock, patch
    import db
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    with patch("db._writer_conn", return_value=conn), patch("db._put_conn"):
        db.log_signal("ZZZ", "HOLD", 0.5, "r", decision={"udr": float("nan"), "ok": 1.0},
                      provenance={"x": float("inf")})
    params = cur.execute.call_args.args[1]
    prov, dec = params[6], params[7]
    assert json.loads(prov.dumps(prov.adapted)) == {"x": None}
    stored = json.loads(dec.dumps(dec.adapted))
    assert stored["udr"] is None and stored["ok"] == 1.0 and stored["nonfinite_replaced"] == 2
    assert stored["nonfinite_paths"] == ["decision.udr", "provenance.x"]


def test_model_output_paths_lead_past_the_cap():
    """More than 50 non-finite values: the decision's model_output paths are
    walked first, so they are inside the 50 kept."""
    import json
    from unittest.mock import MagicMock, patch
    import db
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    with patch("db._writer_conn", return_value=conn), patch("db._put_conn"):
        db.log_signal("ZZZ", "OPEN", 0.8, "r",
                      provenance={f"p{i}": float("nan") for i in range(60)},
                      decision={"model_output": {"expected_return_pct": float("nan")}})
    dec = cur.execute.call_args.args[1][7]
    stored = json.loads(dec.dumps(dec.adapted))
    assert stored["nonfinite_replaced"] == 61 and len(stored["nonfinite_paths"]) == 50
    assert stored["nonfinite_paths"][0] == "decision.model_output.expected_return_pct"


def test_finite_json_records_dotted_paths():
    import db
    replaced: list = []
    out = db._finite_json({"model_output": {"expected_return_pct": float("nan"),
                                            "catalyst": {"date": float("inf")}},
                           "levels": [1.0, float("-inf")]}, replaced, "decision")
    assert out["levels"] == [1.0, None]
    assert replaced == ["decision.model_output.expected_return_pct",
                        "decision.model_output.catalyst.date", "decision.levels.1"]
    bare: list = []
    db._finite_json(float("nan"), bare)
    assert bare == [""]


def test_thesis_writer_stores_null_for_nan():
    """update_latest_thesis and the history row it writes: jsonb rejects
    NaN/inf, so they are stored as null."""
    import json
    from unittest.mock import MagicMock, patch
    import db
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    thesis = {"expected_return_pct": float("nan"), "udr": float("inf"), "summary": "s",
              "levels": [1.5, float("-inf")]}
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
        db.update_latest_thesis("ZZZ", thesis)
    stored = [p for c in cur.execute.call_args_list for p in c.args[1]
              if hasattr(p, "adapted")]
    assert len(stored) == 2    # latest_thesis and thesis_history.thesis_json
    for p in stored:
        assert json.loads(p.dumps(p.adapted)) == {"expected_return_pct": None, "udr": None,
                                                  "summary": "s", "levels": [1.5, None]}
        json.dumps(p.adapted, allow_nan=False)
    assert thesis["udr"] == float("inf")     # the caller's dict is not changed
    conn.rollback.assert_not_called()


def test_thesis_writers_warn_once_with_the_count(caplog):
    from unittest.mock import MagicMock, patch
    import db
    conn = MagicMock()
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"), \
         caplog.at_level("WARNING"):
        db.update_latest_thesis("ZZZ", {"a": float("nan"), "b": [float("inf"), 1.0]})
        warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert warned == [
            "[ZZZ] update_latest_thesis: 2 non-finite value(s) stored as null (a, b.0)"]
        caplog.clear()
        db.set_original_thesis("ZZZ", {"a": float("nan")})
        warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert warned == ["[ZZZ] set_original_thesis: 1 non-finite value(s) stored as null (a)"]
        caplog.clear()
        db.log_thesis_history("ZZZ", {"a": float("nan")})
        warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert warned == ["[ZZZ] log_thesis_history: 1 non-finite value(s) stored as null (a)"]
        caplog.clear()
        db.update_latest_thesis("ZZZ", {"a": 1.0})
        assert not [r for r in caplog.records if r.levelname == "WARNING"]


def _json_params_written(call, **kw):
    """Run a db writer against a mock connection; the Json params it wrote,
    as parsed JSON (dumped with allow_nan=False, as jsonb would reject)."""
    import json
    from unittest.mock import MagicMock, patch
    import db
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    cur.fetchone.return_value = None
    with patch("db._get_conn", return_value=conn), patch("db._writer_conn", return_value=conn), \
         patch("db._put_conn"):
        call(**kw)
    conn.rollback.assert_not_called()
    return [json.loads(json.dumps(p.adapted, allow_nan=False))
            for c in cur.execute.call_args_list for p in c.args[1] if hasattr(p, "adapted")]


def test_set_original_thesis_stores_null_for_nan():
    import db
    written = _json_params_written(db.set_original_thesis, ticker="ZZZ",
                                   thesis={"udr": float("nan"), "s": "x"})
    assert written == [{"udr": None, "s": "x"}] * 3    # original, latest, history


_NAN_SOURCES = [{"type": "news", "score": float("nan")}, {"type": "filing", "w": float("inf")}]
_CLEAN_SOURCES = [{"type": "news", "score": None}, {"type": "filing", "w": None}]


def test_log_trade_outcome_sources_store_null_for_nan():
    import db
    written = _json_params_written(db.log_trade_outcome, approval_id=1, ticker="ZZZ",
                                   action="OPEN", conviction=8, bucket="Compounder",
                                   entry_price=10.0, entry_benchmark_price=500.0,
                                   sources=_NAN_SOURCES, source_count=2)
    assert written == [_CLEAN_SOURCES]


def test_backfill_catalyst_outcome_sources_store_null_for_nan():
    import db
    written = _json_params_written(
        db.backfill_catalyst_outcome, ticker="ZZZ", conviction=8, bucket="Compounder",
        entry_price=10.0, entry_date=None, catalyst_event=None, catalyst_date=None,
        catalyst_is_priced_in=None, expected_return_pct=None, expected_downside_pct=None,
        thesis_summary=None, sources=_NAN_SOURCES, source_count=2)
    assert written == [_CLEAN_SOURCES]


_NAN = float("nan")


def test_log_snapshot_stores_null_for_nan():
    import db
    written = _json_params_written(db.log_snapshot, total_value=1.0, cash=1.0,
                                   positions={"ZZZ": {"pl_pct": _NAN}}, benchmark={"SPY": _NAN})
    assert written == [{"ZZZ": {"pl_pct": None}}, {"SPY": None}]


def test_log_regime_stores_null_for_nan():
    import db
    written = _json_params_written(db.log_regime, regime="Neutral", score=50.0, confidence=0.5,
                                   signals={"vix": _NAN}, portfolio_impact={"beta": [_NAN]},
                                   reasoning="r")
    assert written == [{"vix": None}, {"beta": [None]}]


def test_upsert_trade_ladder_stores_null_for_nan():
    import db
    written = _json_params_written(db.upsert_trade_ladder, ticker="ZZZ",
                                   ladder={"rungs": [{"price": _NAN}],
                                           "valuation_methods_used": [{"w": float("inf")}]})
    assert written == [[{"price": None}], [{"w": None}]]


def test_log_scanner_candidate_stores_null_for_nan():
    import db
    written = _json_params_written(
        db.log_scanner_candidate, ticker="ZZZ", scan_type="daily", composite_score=60,
        technical_score=1, momentum_score=1, catalyst_score=1, thesis_alignment_score=1,
        priority="HIGH", catalyst_detail="", passed_to_analyst=True, regime_at_scan="Neutral",
        setup_gates_detail={"rs": _NAN}, regime_detail={"score": float("-inf")})
    assert written == [{"rs": None}, {"score": None}]


def _strict_json_strings_written(call, **kw):
    """Run a db writer against a mock connection (pool, writer or direct);
    the JSON text params it wrote, parsed rejecting NaN/Infinity as jsonb does."""
    import json
    from unittest.mock import MagicMock, patch
    import db
    conn = MagicMock()
    cur = conn.cursor.return_value.__enter__.return_value
    with patch("db._get_conn", return_value=conn), patch("db._writer_conn", return_value=conn), \
         patch("db._put_conn"), patch("psycopg2.connect", return_value=conn):
        call(**kw)
    conn.rollback.assert_not_called()

    def reject(c):
        raise ValueError(f"non-finite {c}")
    out = []
    for c in cur.execute.call_args_list:
        for p in (c.args[1] if len(c.args) > 1 else ()):
            if isinstance(p, str) and p.startswith(("{", "[")):
                out.append(json.loads(p, parse_constant=reject))
    return out


def test_upsert_fundamentals_raw_stores_null_for_nan():
    import db
    written = _strict_json_strings_written(
        db.upsert_fundamentals, ticker="ZZZ",
        metrics={"market_cap": 1e9, "raw": {"pegRatio": _NAN, "beta": float("inf"), "x": 1}})
    assert written == [{"pegRatio": None, "beta": None, "x": 1}]



def test_upsert_fundamentals_raw_stores_a_non_json_value_as_text():
    import datetime
    import db
    written = _strict_json_strings_written(
        db.upsert_fundamentals, ticker="ZZZ",
        metrics={"market_cap": 1e9, "raw": {"lastSplitDate": datetime.date(2024, 6, 10), "x": 1}})
    assert written == [{"lastSplitDate": "2024-06-10", "x": 1}]

@pytest.mark.parametrize("writer", ["log_activity", "log_boot_activity", "log_activity_direct"])
def test_activity_extra_stores_null_for_nan(writer):
    import db
    kw = {"message": "m", "extra": {"pl": _NAN, "ok": 1}}
    if writer != "log_boot_activity":
        kw.update(stage="s", ticker="ZZZ")
    written = _strict_json_strings_written(getattr(db, writer), **kw)
    assert len(written) == 1 and written[0]["pl"] is None and written[0]["ok"] == 1


@pytest.mark.parametrize("writer", ["set_original_thesis", "update_latest_thesis",
                                    "log_thesis_history"])
def test_a_thesis_cleaning_failure_is_logged_not_raised(writer, caplog):
    from unittest.mock import MagicMock, patch
    import db
    conn = MagicMock()
    with patch("db._get_conn", return_value=conn), patch("db._put_conn") as put, \
         patch("db._finite_json", side_effect=RecursionError("deep")), caplog.at_level("ERROR"):
        getattr(db, writer)("ZZZ", {"a": 1.0})
    conn.cursor.assert_not_called()
    put.assert_called_once_with(conn)
    assert any(f"{writer} failed: deep" in r.getMessage() for r in caplog.records)


def test_udr_check_recomputes_and_flags_a_gate_disagreement():
    """Audit A0700-5: the gate reads the model's own UDR; log it beside the
    ratio its % fields and its dollar targets imply."""
    from agents.analyst import _udr_check
    parsed = {"upside_downside_ratio": 2.9, "expected_return_pct": 15.0, "expected_downside_pct": -10.0,
              "valuation": {"bull_case_target": "$660 (12 months)", "downside_scenario": "$500"}}
    r = _udr_check(parsed, "Current Price: $600.00")
    assert r == {"model": 2.9, "from_pcts": 1.5, "from_targets": 0.6, "gate_disagrees": True,
                 "price_for_2r": 553.33, "price_for_2r_pct": -7.78}
    # (553.33 - 500) * 2 == 660 - 553.33: the model's own 2:1 point (audit A2059-2).
    agree = _udr_check({**parsed, "upside_downside_ratio": 1.4}, "Current Price: $600.00")
    assert agree["gate_disagrees"] is False


def test_udr_check_tolerates_missing_and_nonsense_fields():
    from agents.analyst import _udr_check
    r = _udr_check({"upside_downside_ratio": "n/a", "expected_downside_pct": 0,
                    "valuation": {"bull_case_target": "$500", "downside_scenario": "$700"}}, "Current Price: $600.00")
    assert r == {"model": None, "from_pcts": None, "from_targets": None, "gate_disagrees": False,
                 "price_for_2r": None, "price_for_2r_pct": None}
    assert _udr_check({"valuation": "x"}, "")["from_targets"] is None


def test_event_burst_shadow_counts_other_recent_events():
    """Audit A0700-2: separate reports minutes apart never corroborate."""
    from agents.analyst import _event_burst
    trig = {"path": "event", "url": "u3", "title": "Truist raises MSFT target"}
    prior = [{"url": "u1", "title": "a"}, {"url": "u2", "title": "b"}, {"url": "u3", "title": "c"}]
    with patch("db.recent_event_verdicts", return_value=prior):
        r = _event_burst("MSFT", trig, ["sources 1 < 2: OPEN -> WATCH"])
    assert r.pop("window_end")
    assert r == {"window_min": 15, "published_at": None, "prior_events": 3, "other_distinct_events": 2,
                 "would_merge": True, "source_gate_hit": True}
    assert _event_burst("MSFT", {"path": "scheduled_review"}, []) is None
    with patch("db.recent_event_verdicts", return_value=[]):
        assert _event_burst("MSFT", trig, [])["would_merge"] is False
    with patch("db.recent_event_verdicts", side_effect=RuntimeError("db down")):
        assert "error" in _event_burst("MSFT", trig, [])


def test_trigger_record_notes_when_the_brief_cut_the_event_text():
    from agents.analyst import trigger_record
    from context_engine import EVENT_TEXT_CAP
    long = trigger_record("event", {"source": "edgar", "text": "x" * (EVENT_TEXT_CAP + 1)})
    assert long["text_len"] == EVENT_TEXT_CAP + 1 and long["text_truncated"] is True
    short = trigger_record("event", {"source": "news", "text": "short"})
    assert short["text_truncated"] is False
    assert "text_len" not in trigger_record("daily_scan", {"source": "scanner"})
