"""Brief price quote source (gap hunt 2026-11-24 item 2): when the brief's
price comes from the latest quote, the trigger record says whether that
quote came from 1-min bars or from the daily-bar fallback (the prior close,
as at the open when IBKR returns no 1-min bars). Record only: the price, the
brief and every analyst input are unchanged. No broker, DB or LLM."""
from contextlib import ExitStack
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from agents import crew

BAR = datetime(2026, 11, 24, 14, 31, tzinfo=timezone.utc)
_EVENT = {"ticker": "NVDA", "source": "news", "title": "NVIDIA and Intel slide", "text": "x"}


def _legs(quote):
    yf = MagicMock()
    yf.Ticker.return_value.info = {"regularMarketPrice": None, "postMarketPrice": None,
                                   "preMarketPrice": None}
    yf.Ticker.return_value.fast_info = MagicMock(last_price=None)
    return [patch("market_data.get_session_quote", return_value=None),
            patch("ingestion.polygon_stream.get_snapshot", return_value={}),
            patch("market_data.get_latest_quotes", return_value={"NVDA": quote}),
            patch.dict("sys.modules", {"yfinance": yf})]


def _deep(price_source):
    """deep_analyze with the real _get_price over a latest quote; the brief
    is rendered from every input assemble_brief gets."""
    seen = {}
    quote = {"mid": 165.05, "is_stale": True, "bar_time": "2026-11-21", "bar_time_utc": None}
    if price_source is not None:
        quote["price_source"] = price_source

    def fake_brief(event, positions, client, current_price=None):
        return f"BRIEF {sorted(event.items())} {positions} price={current_price!r}"

    def fake_analyze(candidate, situation_brief="", regime_packet=None, trigger=None):
        seen.update(candidate=dict(candidate), brief=situation_brief, trigger=dict(trigger))
        return {"action": "HOLD", "ticker": "NVDA", "conviction": 5, "pass_to_risk": False}
    with ExitStack() as st:
        for p in _legs(quote) + [
                patch("ibkr.IBKRClient", return_value=MagicMock()),
                patch("context_engine.assemble_brief", fake_brief),
                patch("agents.crew._get_positions", return_value={}),
                patch("agents.analyst.analyze", fake_analyze),
                patch("agents.market_regime.get_cached_regime", return_value={"regime": "Neutral"}),
                patch("knowledge_loader.get_watchlist_entry", return_value={}),
                patch("agents.crew._c6_bar_unrouted")]:
            st.enter_context(p)
        crew.deep_analyze(dict(_EVENT), {"relevant": True})
    return seen


def test_a_daily_fallback_quote_is_named_on_the_trigger():
    t = _deep("daily_fallback")["trigger"]
    assert t["brief_price_source"] == "latest_quote" and t["brief_price_quote_source"] == "daily_fallback"
    assert t["brief_price"] == 165.05 and t["brief_price_is_stale"] is True
    assert _deep("1min")["trigger"]["brief_price_quote_source"] == "1min"
    assert _deep(None)["trigger"]["brief_price_quote_source"] is None


def test_the_brief_and_the_analyst_inputs_are_the_same_whatever_the_quote_source():
    """The brief text, the candidate and every other trigger key are the same
    for a daily-fallback quote, a 1-min quote and a quote that carries no
    source (the record before this change): only the new key differs."""
    runs = [_deep(s) for s in ("daily_fallback", "1min", None)]
    assert runs[0]["brief"] == runs[1]["brief"] == runs[2]["brief"]
    assert "price=165.05" in runs[0]["brief"] and "daily_fallback" not in runs[0]["brief"]
    cands = [{k: v for k, v in r["candidate"].items() if k != "held_as_of"} for r in runs]
    assert cands[0] == cands[1] == cands[2]          # held_as_of is the clock
    skip = {"brief_price_quote_source", "brief_built_at", "story_dedup"}
    strip = [{k: v for k, v in r["trigger"].items() if k not in skip} for r in runs]
    assert strip[0] == strip[1] == strip[2]


@pytest.mark.parametrize("legs, qsrc", [
    ([patch("market_data.get_session_quote", return_value={"price": 101.0, "bar_time": BAR})], None),
    ([patch("market_data.get_session_quote", return_value=None),
      patch("ingestion.polygon_stream.get_snapshot", return_value={"price": 102.0})], None),
])
def test_other_sources_have_no_quote_source(legs, qsrc):
    info = {}
    with ExitStack() as st:
        for p in legs:
            st.enter_context(p)
        crew._get_price("NVDA", None, info=info)
    assert info["quote_price_source"] is qsrc
    assert crew._brief_price_record(info, BAR.isoformat())["brief_price_quote_source"] is qsrc


def test_the_sizing_arrival_record_is_unchanged():
    """The sizing call shares _get_price's info; its arrival record keeps
    its own keys (the new info key is not copied there)."""
    info = {"source": "latest_quote", "as_of": None, "is_stale": True, "as_of_utc": None,
            "quote_price_source": "daily_fallback"}
    rec = crew._arrival_record({"provenance": {}}, 165.05, info)
    assert "quote_price_source" not in rec and "brief_price_quote_source" not in rec
    assert rec["sizing_price_source"] == "latest_quote" and rec["sizing_price_is_stale"] is True


def test_crew_is_not_a_brief_module():
    from agents import analyst
    assert "agents.crew" not in analyst._BRIEF_MODULES and "crew" not in analyst._BRIEF_MODULES
