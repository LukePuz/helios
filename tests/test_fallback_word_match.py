"""Keyword-fallback ticker match (gap hunt 2026-11-24 item 1): the fallback
finds tickers by substring ("volume" names V, "interest" names TER), which
can turn relevance on for an item whose own ticker isn't on the watchlist.
A whole-token, case-sensitive list is recorded next to it with the
relevance each would give; SCREENER_FALLBACK_WORD_MATCH (default off) would
use it. A held-name override on a fallback screen records the model, since
its ticker list is then the fallback's. No DB, Redis or 7B."""
from unittest.mock import patch

import pytest

import config
from agents import screener

OPTIONS_TEXT = ("{t} options (free proxy): NEUTRAL (call/put volume ratio 55%). "
                "Total contract volume: 12,345. Notable open-interest concentration at a single strike.")


def _opt(ticker):
    return {"ticker": ticker, "source": "options", "title": f"Unusual options activity: {ticker}",
            "text": OPTIONS_TEXT.format(t=ticker)}


def test_the_word_match_flag_ships_off():
    assert config.SCREENER_FALLBACK_WORD_MATCH is False


@pytest.mark.switches(SCREENER_FALLBACK_WORD_MATCH=False)
def test_off_the_fallback_is_unchanged_and_records_both_lists():
    r = screener._keyword_fallback(_opt("APLD"))
    assert r["relevant"] is True and r["urgency"] == "immediate"
    assert r["affected_tickers"] == ["APLD", "TER", "V"]              # today's 09:35 APLD screen
    w = r["fallback_wordmatch"]
    assert w["affected_substring"] == ["APLD", "TER", "V"] and w["affected_wordmatch"] == ["APLD"]
    assert w["would_relevant_substring"] is True and w["would_relevant_wordmatch"] is True
    assert w["urgent_keyword"] is True and w["word_match_on"] is False


@pytest.mark.switches(SCREENER_FALLBACK_WORD_MATCH=False)
def test_a_substring_hit_turns_relevance_on_for_an_off_watchlist_ticker():
    r = screener._keyword_fallback(_opt("ZZZZ"))
    assert r["relevant"] is True and r["affected_tickers"] == ["TER", "V"]
    w = r["fallback_wordmatch"]
    assert w["affected_wordmatch"] == [] and w["would_relevant_wordmatch"] is False


@pytest.mark.switches(SCREENER_FALLBACK_WORD_MATCH=True)
def test_on_the_fallback_uses_whole_tokens():
    r = screener._keyword_fallback(_opt("ZZZZ"))
    assert r["relevant"] is False and r["affected_tickers"] == [] and r["urgency"] == "eod"
    assert r["fallback_wordmatch"]["word_match_on"] is True
    r = screener._keyword_fallback(_opt("APLD"))
    assert r["relevant"] is True and r["affected_tickers"] == ["APLD"]


@pytest.mark.parametrize("text, expect", [
    ("Snowflake says now is the time to be bold", []),               # now, be: ordinary words
    ("ServiceNow (NOW) wins contract", ["NOW"]),
    ("Visa V and Mastercard MA sign a contract", ["V", "MA"]),
    ("NVDA-led rally; AMD.", ["NVDA", "AMD"]),
    ("NVDAX and XAMD are not tickers here", []),
])
def test_whole_token_case_sensitive(text, expect):
    sub, word = screener._fallback_ticker_matches({"ticker": "ZZZZ", "title": "", "text": text})
    assert sorted(word) == sorted(expect)                            # watchlist order
    assert set(expect) <= set(sub)                                   # the substring list is wider


def test_the_event_ticker_leads_both_lists():
    sub, word = screener._fallback_ticker_matches({"ticker": "nvda", "title": "x", "text": ""})
    assert sub == word == ["NVDA"]


def test_a_recap_records_no_relevance_either_way():
    r = screener._keyword_fallback({"ticker": "ZZZZ", "title": "Is Visa V a buy? Here's why",
                                    "text": "contract"})
    assert r["relevant"] is False
    w = r["fallback_wordmatch"]
    assert w["low_signal"] is True and w["would_relevant_substring"] is False
    assert w["would_relevant_wordmatch"] is False and w["affected_wordmatch"] == ["V"]


# ── through screen() ────────────────────────────────────────────────────────

class _Redis:
    def set(self, *a, **k):
        return True


def _screen(event, reply, held=False):
    with patch("agents.screener._call_ollama", return_value=reply), patch("feed.emit"), \
         patch("agents.screener._note_keyword_fallback"), \
         patch("db.get_position_stop", return_value={"stop_price": 1.0} if held else None), \
         patch("stop_lock._redis", return_value=_Redis()):
        return screener.screen(dict(event))


def test_the_record_goes_to_provenance_not_the_result():
    out = _screen(_opt("APLD"), None)
    assert "fallback_wordmatch" not in out
    prov = out["provenance"]
    assert prov["model"] == "keyword_fallback" and prov["fallback_reason"] == "ollama_unavailable"
    assert prov["fallback_wordmatch"]["affected_wordmatch"] == ["APLD"]
    seven_b = _screen(_opt("APLD"), '{"relevant": false, "urgency": "eod", "reason": "x", '
                                    '"new_fact": false, "affected_tickers": []}')
    assert seven_b["provenance"]["fallback_wordmatch"] is None


def test_a_held_override_on_a_fallback_screen_names_the_model():
    neg = {"ticker": "NVDA", "source": "news", "title": "Nvidia shares slump after weak demand",   # no urgent keyword
           "text": "x"}
    rec = _screen(neg, None, held=True)["provenance"]["held_override_ticker"]
    assert rec["event"] == "override" and rec["model"] == "keyword_fallback"
    assert rec["tickers"] == [] and rec["names_ticker"] is False     # the fallback's empty list
    rec = _screen(neg, '{"relevant": false, "urgency": "eod", "reason": "x", "new_fact": false, '
                       '"affected_tickers": ["NVDA"]}', held=True)["provenance"]["held_override_ticker"]
    assert rec["model"] == config.SCREENER_MODEL and rec["names_ticker"] is True
