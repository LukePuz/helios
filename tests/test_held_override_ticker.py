"""Held-override ticker tag (roadmap 04e9 N3): a held name's screener
override, or its cooldown skip, records the 7B's affected_tickers, whether
they name the held ticker, whether the title names it, and what a rule
requiring the ticker in that list would have done. Record only: the
override, its cooldown key and routing are unchanged. No DB, Redis or 7B."""
import importlib.util
import os
from unittest.mock import MagicMock, patch

import pytest

from agents import screener

NEG_FOREX = "Dollar slumps as yen surges after weak data"           # tagged to NVDA by a feed
NEG_NVDA = "Nvidia shares slump after weak guidance"


class _Redis:
    def __init__(self, free=True):
        self.free, self.calls = free, []

    def set(self, key, value, nx=None, ex=None):
        self.calls.append((key, value, nx, ex))
        return True if self.free else None


def _screen(reply, title=NEG_FOREX, source="news", held=True, free=True, ticker="NVDA"):
    r = _Redis(free)
    with patch("agents.screener._call_ollama", return_value=reply), patch("feed.emit"), \
         patch("db.get_position_stop", return_value={"stop_price": 1.0} if held else None), \
         patch("stop_lock._redis", return_value=r):
        out = screener.screen({"ticker": ticker, "source": source, "title": title, "text": "x"})
    return out, out["provenance"].get("held_override_ticker"), r


def _reply(relevant=False, tickers="[]"):
    t = "" if tickers is None else f', "affected_tickers": {tickers}'
    return ('{"relevant": %s, "urgency": "eod", "reason": "macro", "new_fact": false%s}'
            % ("true" if relevant else "false", t))


def test_the_titles_used_here_read_negative():
    assert screener.title_tone(NEG_FOREX) in ("neg", "mixed")
    assert screener.title_tone(NEG_NVDA) in ("neg", "mixed")


@pytest.mark.parametrize("tickers, names, skip", [
    ("[]", False, True),                       # the 05:32 forex headline's shape
    ('["EURUSD", "JPY"]', False, True),
    ('["nvda"]', True, False),
    (None, None, True),                        # no list in the reply
])
def test_an_override_records_whether_the_7b_tied_it_to_the_ticker(tickers, names, skip):
    out, rec, redis = _screen(_reply(tickers=tickers))
    assert out["relevant"] is True and out["override"] == "held_negative_or_rating"
    assert rec["event"] == "override" and rec["kind"] == "headline"
    assert rec["names_ticker"] is names and rec["would_skip"] is skip
    assert rec["rule"] == "held_ticker_in_7b_tickers"
    assert rec["tickers"] == (None if tickers is None else
                              [t.upper() for t in __import__("json").loads(tickers)])
    assert rec["title_names_company"] is False


def test_the_title_naming_the_company_is_recorded():
    _, rec, _ = _screen(_reply(tickers="[]"), title=NEG_NVDA)
    assert rec["title_names_company"] is True and rec["would_skip"] is True


def test_a_rating_override_and_a_cooldown_skip_are_recorded():
    _, rec, _ = _screen(_reply(), title="Firm down NVDA: Buy to Hold", source="analyst_ratings")
    assert (rec["event"], rec["kind"]) == ("override", "rating")
    out, rec, _ = _screen(_reply(tickers='["NVDA"]'), free=False)
    assert out["relevant"] is False and out.get("override_skipped") == "cooldown"
    assert rec["event"] == "cooldown_skip" and rec["names_ticker"] is True and rec["would_skip"] is False


def test_no_record_when_there_is_no_override():
    assert _screen(_reply(), held=False)[1] is None                     # not held
    assert _screen(_reply(), title="Nvidia rallies to a record")[1] is None   # not negative
    assert _screen(_reply(relevant=True, tickers='["NVDA"]'))[1] is None      # the 7B passed it


def test_routing_and_the_cooldown_key_are_unchanged():
    """Same result (apart from provenance) and the same Redis cooldown call
    with the record as without it."""
    for kw in ({}, {"free": False}, {"held": False}):
        out, _, redis = _screen(_reply(), **kw)
        with patch.object(screener, "_held_override_ticker_record", return_value=None):
            base, _, base_redis = _screen(_reply(), **kw)
        strip = lambda d: {k: v for k, v in d.items() if k != "provenance"}
        assert strip(out) == strip(base) and redis.calls == base_redis.calls


def test_a_failing_record_never_breaks_the_screen():
    with patch.object(screener, "_readthrough_record", side_effect=RuntimeError("bad reply")):
        rec = screener._held_override_ticker_record({"override": "held_negative_or_rating"},
                                                    "NVDA", "news", "t")
    assert rec == {"error": "RuntimeError"}
    # A reply whose list is unreadable is recorded as no list, not an error.
    rec = screener._held_override_ticker_record(
        {"override": "held_negative_or_rating", "affected_tickers": "NVDA, AMD"}, "NVDA", "news", "t")
    assert rec["tickers"] is None and rec["names_ticker"] is None and rec["would_skip"] is True
    # Even if it did raise, the screen's provenance try catches it: the
    # provenance is lost (as for any provenance failure), the override stands.
    with patch.object(screener, "_held_override_ticker_record", side_effect=RuntimeError("x")), \
         patch("agents.screener._call_ollama", return_value=_reply()), patch("feed.emit"), \
         patch("db.get_position_stop", return_value={"stop_price": 1.0}), \
         patch("stop_lock._redis", return_value=_Redis()):
        out = screener.screen({"ticker": "NVDA", "source": "news", "title": NEG_FOREX, "text": "x"})
    assert out["relevant"] is True and out["override"] == "held_negative_or_rating"


# ── the readout ──────────────────────────────────────────────────────────────

_P = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "scripts", "held_override_readout.py")
_spec = importlib.util.spec_from_file_location("held_override_readout_t", _P)
hor = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hor)


def test_readout_counts_new_and_derived_rows_per_day():
    new = {"held_override_ticker": {"event": "override", "tickers": [], "names_ticker": False,
                                    "title_names_company": False, "would_skip": True}}
    old_override = {"override": "held_negative_or_rating", "affected_tickers": ["NVDA"],
                    "title_names_ticker": True}
    old_no_list = {"override": "held_negative_or_rating", "title_names_ticker": False,
                   "model": "keyword_fallback"}
    old_skip = {"would_pass_held_negative": {"override_skipped": "cooldown"}, "affected_tickers": []}
    rows = [("2026-11-23", "SCREENED_IN", new, "NVDA"),
            ("2026-11-23", "SCREENED_IN", old_override, "NVDA"),
            ("2026-11-23", "SCREENED_IN", old_no_list, "AMD"),
            ("2026-11-24", "SCREENED_OUT", old_skip, "NVDA"),
            ("2026-11-24", "SCREENED_IN", {"override": None}, "NVDA"),            # not an override
            ("2026-11-24", "SCREENED_OUT", {"override": OVERRIDE_ON_OUT}, "NVDA")]
    out = hor.tally(rows)
    o = out["2026-11-23"]["override"]
    assert (o["n"], o["would_skip"], o["no_list"], o["list_without_ticker"], o["list_with_ticker"],
            o["title_names"], o["derived"]) == (3, 2, 1, 1, 1, 1, 2)
    s = out["2026-11-24"]["cooldown_skip"]
    assert (s["n"], s["would_skip"], s["derived"]) == (1, 1, 1)
    assert out["2026-11-24"]["override"]["n"] == 0
    text = hor.readout(out)
    assert "| 2026-11-23 | 3 | 2 (67%) | 1 | 1 | 1 | 0 | 0 | 2 | 1 |" in text
    assert out["2026-11-23"]["override"]["fallback"] == 1
    assert "| all | 3 | 2 (67%) |" in text and "research choice (Luke)" in text


OVERRIDE_ON_OUT = "held_negative_or_rating"    # an override is a pass: on a SCREENED_OUT row it isn't counted


def test_readout_refuses_without_the_transaction_pooler(monkeypatch, capsys):
    monkeypatch.setenv("SUPABASE_PORT", "5432")
    with patch.object(hor, "_fetch") as f:
        assert hor.main([]) == 2
    f.assert_not_called()
    src = open(_P).read()
    assert "READ ONLY" in src and "rollback()" in src
    for verb in ("INSERT", "UPDATE ", "DELETE", "set_state", "log_activity"):
        assert verb not in src
