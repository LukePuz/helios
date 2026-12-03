"""decision.prior_verdicts_72h on held reviews (audit 2026-11-26-1053 #1):
besides OPEN and ADD, a verdict on a held-review path (scheduled_review,
earnings_review, plan_level_review) records the ticker's verdicts of the
previous 72 h. Record only: the read happens after the model call, nothing
reads the key, and the prompt is the same with it. Synthetic data."""
import json
from contextlib import ExitStack
from unittest.mock import MagicMock, patch

import pytest

from agents import analyst

PRIOR = [{"timestamp": "2026-11-26 15:14:00+00:00", "signal": "HOLD", "conviction": 7, "udr": 3.48},
         {"timestamp": "2026-11-26 12:13:00+00:00", "signal": "ADD", "conviction": 7, "udr": 2.1}]
WANT = [{"t": "2026-11-26 15:14", "signal": "HOLD", "c": 7, "udr": 3.48},
        {"t": "2026-11-26 12:13", "signal": "ADD", "c": 7, "udr": 2.1}]


def _analyze(action, trigger, held_review=False, recent_error=False):
    parsed = {
        "action": action, "conviction": 6, "thesis_strength": 4, "catalyst_quality": 3,
        "valuation_risk_reward": 3, "data_completeness": 4, "thesis_bucket": "Accelerator",
        "thesis_summary": "t", "expectation_gap": {}, "catalyst": {"event": "e", "date": "2026-12-20"},
        "valuation": {"current_multiple": "30x", "peer_range": "25x to 40x",
                      "bull_case_target": "$130", "downside_scenario": "$90"},
        "expected_return_pct": 20.0, "expected_downside_pct": 10.0, "key_risks": [],
        "pass_to_risk": action in ("OPEN", "ADD"), "upside_downside_ratio": 2.0, "reasoning": "r",
        "sources": [{"type": "news", "detail": "a - Reuters"}, {"type": "news", "detail": "b"}],
    }
    order = MagicMock()
    order.ollama.return_value = json.dumps(parsed)
    order.recent.return_value = PRIOR
    if recent_error:
        order.recent.side_effect = RuntimeError("db down")
    order.log_signal.return_value = 105718
    patches = [
        patch("agents.analyst._call_ollama", order.ollama),
        patch("db.get_recent_verdicts", order.recent),
        patch("knowledge_loader.load_thesis", return_value=""),
        patch("knowledge_loader.load_philosophy", return_value=""),
        patch("knowledge_loader.get_watchlist_entry", return_value={"role": "Accelerator"}),
        patch("agents.chase_risk.compute_chase_risk", return_value=None),
        patch("agents.price_action.compute_price_action", return_value=None),
        patch("db.get_fundamentals", return_value={"market_cap": 1}),
        patch("db.get_latest_signal_for", return_value=None),
        patch("db.get_conviction_calibration", return_value=[]),
        patch("db.get_trade_ladder", return_value=None),
        patch("db.log_signal", order.log_signal),
        patch("feed.emit"),
        patch("agents.news_timeline.enqueue", return_value=True),
    ]
    cand = {"ticker": "NVDA", "role": "Accelerator", "tier": "Core", "sector": "Semis",
            "composite_score": 60}
    if held_review:
        cand["held_review"] = True
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        analyst.analyze(cand, situation_brief="Current Price: $25.00\n",
                        regime_packet={"regime": "Neutral", "score": 50, "reasoning": ""},
                        trigger=analyst.trigger_record(trigger["path"], trigger) if trigger else None)
    return order


def _recorded(order):
    return order.log_signal.call_args.kwargs["decision"]["prior_verdicts_72h"]


def _reads(order):
    """get_recent_verdicts calls made for this record: ticker only, default 72 h."""
    return [c for c in order.recent.call_args_list if c.args == ("NVDA",) and not c.kwargs]


REVIEW = {"path": "scheduled_review", "source": "portfolio_review", "type": "scheduled review",
          "title": "Periodic position review — NVDA", "text": ""}
EARN = {"path": "earnings_review", "source": "earnings", "type": "earnings review",
        "title": "Earnings review — NVDA", "text": ""}
PLAN = {"path": "plan_level_review", "source": "plan_watcher", "type": "plan level review",
        "title": "Plan level hit — NVDA: target (190)", "text": ""}
EVENT = {"path": "event", "source": "google_news", "type": "news",
         "title": "Does S&P's Credit Warning Matter For Nvidia Stock?", "url": "https://x/1"}
SCAN = {"path": "daily_scan", "source": "scanner"}


@pytest.mark.parametrize("trigger", [REVIEW, EARN, PLAN])
@pytest.mark.parametrize("action", ["HOLD", "WATCH", "TRIM", "EXIT"])
def test_held_reviews_record_the_prior_72h(trigger, action):
    order = _analyze(action, trigger, held_review=True)
    assert _recorded(order) == WANT
    assert len(_reads(order)) == 1


@pytest.mark.parametrize("trigger, held", [(EVENT, False), (SCAN, False), (SCAN, True), (None, False),
                                           ({"path": "backfill", "source": "portfolio_review"}, False)])
def test_a_hold_off_the_review_paths_still_records_none(trigger, held):
    order = _analyze("HOLD", trigger, held_review=held)
    assert _recorded(order) is None
    assert _reads(order) == []


@pytest.mark.parametrize("trigger", [EVENT, SCAN, REVIEW])
def test_an_add_records_it_on_any_path_as_before(trigger):
    assert _recorded(_analyze("ADD", trigger)) == WANT


def test_the_read_is_after_the_model_call():
    """Read after the reply, so nothing it returns can reach the prompt."""
    order = _analyze("HOLD", REVIEW, held_review=True)
    names = [c[0] for c in order.mock_calls]
    first_read = next(i for i, c in enumerate(order.mock_calls)
                      if c[0] == "recent" and c.args == ("NVDA",) and not c.kwargs)
    assert names.index("ollama") < first_read < names.index("log_signal")


def test_the_prompt_is_the_same_with_and_without_the_record():
    on = _analyze("HOLD", REVIEW, held_review=True)
    with patch.object(analyst, "_PRIOR_VERDICTS_REVIEW_PATHS", ()):
        off = _analyze("HOLD", REVIEW, held_review=True)
    assert _recorded(off) is None and _recorded(on) == WANT
    assert on.ollama.call_args == off.ollama.call_args


def test_a_failed_read_records_none_and_the_verdict_is_logged():
    order = _analyze("HOLD", REVIEW, held_review=True, recent_error=True)
    assert order.log_signal.called and _recorded(order) is None


def test_the_review_paths_are_crews_held_review_paths():
    from agents import crew
    assert analyst._PRIOR_VERDICTS_REVIEW_PATHS == crew._HELD_REVIEW_PATHS


@pytest.mark.parametrize("action, trigger, want", [
    ("OPEN", None, True), ("ADD", "x", True), ("HOLD", None, False), ("HOLD", "not a dict", False),
    ("HOLD", {"path": "scheduled_review"}, True), ("HOLD", {"path": "event"}, False),
    ("WATCH", {}, False)])
def test_prior_verdicts_due(action, trigger, want):
    assert analyst._prior_verdicts_due(action, trigger) is want


def test_template_shas_unchanged():
    assert analyst._template_shas() == {
        "prompt_template_sha": "6b93fe2037b7", "brief_template_sha": "2d7efec589d0",
        "prompt_template_full_sha": "c553694b23b4", "brief_template_full_sha": "a994de527dcd",
        "prompt_db_queries_sha": "1ce9c6ccff32", "addon_template_sha": "ea7b89255103"}
