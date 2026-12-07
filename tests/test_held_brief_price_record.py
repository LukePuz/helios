"""Held reviews record where the brief's price came from (limitations audit
2026-12-05 23:23 #4); the price passed to the brief is unchanged."""
from unittest.mock import patch

from agents import crew


def _run(positions, get_price=None):
    seen = {}

    def fake_analyze(candidate, **kw):
        seen.update(kw)
        return {"action": "HOLD"}

    def fake_brief(event, positions, client, current_price=None):
        seen["brief_price_arg"] = current_price
        return "brief"

    with patch("context_engine.assemble_brief", side_effect=fake_brief), \
         patch("knowledge_loader.get_watchlist_entry", return_value={"role": "Compounder"}), \
         patch("agents.crew._get_price", side_effect=get_price) as gp, \
         patch("agents.crew._brief_price_stale_record",
               return_value={"brief_price_session_open": False,
                             "brief_price_stale_derived": True}), \
         patch("agents.analyst.analyze", side_effect=fake_analyze):
        crew._analyze_held_position("NVDA", None, positions, {"regime": "Neutral"})
    return seen, gp


def test_cache_price_is_recorded_as_portfolio_cache():
    seen, gp = _run({"NVDA": {"current_price": 100.0}})
    gp.assert_not_called()
    t = seen["trigger"]
    assert seen["brief_price_arg"] == 100.0
    assert t["brief_price"] == 100.0 and t["brief_price_source"] == "portfolio_cache"
    assert t["brief_price_as_of"] is None and t["brief_price_age_s"] is None
    assert t["brief_built_at"] and t["brief_price_stale_derived"] is True


def test_fallback_price_records_the_source_it_used():
    def fake_get_price(ticker, client, info=None):
        info.update(source="latest_quote", as_of=None, is_stale=False, as_of_utc=None,
                    quote_price_source="1min")
        return 99.0
    seen, gp = _run({}, get_price=fake_get_price)
    gp.assert_called_once()
    t = seen["trigger"]
    assert seen["brief_price_arg"] == 99.0 and t["brief_price"] == 99.0
    assert t["brief_price_source"] == "latest_quote" and t["brief_price_quote_source"] == "1min"
    assert t["brief_price_is_stale"] is False
