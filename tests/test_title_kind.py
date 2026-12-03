"""Title kinds (roadmap 04eh; audit 2026-11-24 14:56 #3): rating-action and
"why it's moving" titles are tagged in screener provenance with their
direction and what the screen did, so pass rates can be counted. Record
only: the screen, the prompt and routing are unchanged. No DB, Redis or
7B."""
from unittest.mock import patch

import pytest

import config
from agents import screener, title_kind
from scripts import title_kind_readout as ro


def _kd(title):
    r = title_kind.classify(title)
    return None if r is None else (r["title_kind"], r["direction"])


# ── the patterns ────────────────────────────────────────────────────────────

def test_the_11_24_mrvl_items():
    assert _kd("Susquehanna Cut Its Marvell Target to $225 From $300. It Still Sees [84%] Upside") \
        == ("rating_action", "down")
    assert _kd("Marvell: Don't Fight The Market; Sell (Rating Downgrade) - Seeking Alpha") \
        == ("rating_action", "down")
    assert _kd("Why Marvell Stock Is Moving With Nvidia Fueled AI Chip Optimism") \
        == ("why_moving", None)


@pytest.mark.parametrize("title, expect", [
    # analyst_ratings feed forms
    ("William Blair down NVDA: Outperform → Market Perform", ("rating_action", "down")),
    ("Baird down NVDA: Outperform → Neutral, price target lowers to $200 (from $500)",
     ("rating_action", "down")),
    ("William Blair up AMD: Market Perform → Outperform", ("rating_action", "up")),
    ("Bernstein main MA: Outperform, price target raises to $764 (from $730)", ("rating_action", "up")),
    ("Macquarie main CRWV: Outperform, price target lowers to $120 (from $130)",
     ("rating_action", "down")),
    ("Keybanc reit RKLB: Overweight, price target maintains to $100 (from $100)", None),
    # news forms
    ("HSBC downgrades Nvidia, says stock to struggle until new CEO named - CNBC",
     ("rating_action", "down")),
    ("RGTI Maintains by Needham -- Price Target Lowered to $15.00 - GuruFocus", ("rating_action", "down")),
    ("Applied Materials, Inc. Stock 12-Month Price Target Cut to $631.5, Implies 66% Upside",
     ("rating_action", "down")),
    ("JPMorgan grows wary on AI-exposed industrials, lowers price targets", ("rating_action", "down")),
    ("AST SpaceMobile Rises 5% as B. Riley Upgrades, Says Launch Risks Are Priced In",
     ("rating_action", "up")),
    ("Morgan Stanley raises its Meta price target to $900", ("rating_action", "up")),
    ("Tuesday's Top Upgrades and Downgrades: Cloudflare, Deckers", ("rating_action", "mixed")),
    ("Nvidia's Annual GPU Upgrades Are Changing the HBM Investment Outlook", None),
    ("Robinhood (NASDAQ:HOOD) Stock Falls 2.4% - Time to Sell? - MarketBeat", None),
    ("Start-ups target the AI inference market", None),
    # why it's moving
    ("Why Is Marvell Technology Stock Falling 5% Today?", ("why_moving", "down")),
    ("Why Marvell Technology stock is nosediving - StockStory", ("why_moving", "down")),
    ("What Is Going on With Marvell Tech Stock on Tuesday? - Benzinga", ("why_moving", None)),
    ("What's Going On With Microsoft Stock Wednesday? - Benzinga", ("why_moving", None)),
    ("IBM Stock Moves Lower: What's Going On? - Benzinga", ("why_moving", "down")),
    ("Why Did Alphabet Stock Move?", ("why_moving", None)),
    ("Why Did Intel Stock Lose 7%?", ("why_moving", "down")),
    ("Why Micron Stock Finally Popped Today", ("why_moving", "up")),
    ("Why is Tesla stock gaining 12% today? - TradingView", ("why_moving", "up")),
    ("Why AMD Shares Are Surging and What a $10,000 Investment Could Be Worth", ("why_moving", "up")),
    ("Why Is nVent (NVT) Stock Up Today? Peers Rally on Nvidia CEO News", ("why_moving", "up")),
    ("Crypto Stocks Rebound — Why COIN, CRCL, NXXT Are Moving Today", ("why_moving", None)),
    ("Why ServiceNow Stock Looks Like the Better Buy Than Salesforce.", None),
    ("Why CrowdStrike CEO George Kurtz is looking forward to the IPOs", None),
    ("Why Cathie Wood is doubling down on Tesla", None),
    ("Marvell Sinks 8%, Intel Down 6% as Chip Stocks Give Back the Rally", None),
    ("Microsoft beats earnings estimates and lifts dividend", None),
    ("", None),
    (None, None),
])
def test_kinds_and_directions(title, expect):
    assert _kd(title) == expect


def test_a_title_of_both_kinds_is_a_rating_action():
    r = title_kind.classify("Why Is Nvidia Stock Falling Today? HSBC Downgrades It")
    assert r["title_kind"] == "rating_action" and r["direction"] == "down"
    assert r["kinds"] == ["rating_action", "why_moving"] and r["why_pattern"] == "why_stock"


def test_the_screeners_own_rating_patterns_are_reused():
    pats = [p for _d, p in title_kind._rating_patterns()]
    assert pats[0] is screener._RATING_DOWN and pats[1] is screener._PT_LOWERED


def test_patterns_sha():
    sha = title_kind.patterns_sha()
    assert len(sha) == 12 and int(sha, 16) >= 0 and sha == title_kind.patterns_sha()


def test_the_switch_ships_on():
    import importlib.util
    spec = importlib.util.spec_from_file_location("_cfg_tk", config.__file__)
    shipped = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(shipped)
    assert shipped.TITLE_KIND_SHADOW_ENABLED is True


# ── through screen() ────────────────────────────────────────────────────────

class _Redis:
    def set(self, *a, **k):
        return True


def _reply(relevant, new_fact):
    return (f'{{"relevant": {str(relevant).lower()}, "urgency": "eod", "reason": "x", '
            f'"new_fact": {str(new_fact).lower()}, "affected_tickers": ["MRVL"]}}')


def _screen(title, reply, held=False, source="news"):
    with patch("agents.screener._call_ollama", return_value=reply), patch("feed.emit"), \
         patch("agents.screener._note_keyword_fallback"), \
         patch("agents.screener._log_would_bypass_post_print"), \
         patch("agents.screener._title_names_ticker", return_value=True), \
         patch("db.get_position_stop", return_value={"stop_price": 1.0} if held else None), \
         patch("stop_lock._redis", return_value=_Redis()):
        return screener.screen({"ticker": "MRVL", "source": source, "title": title, "text": "x"})


@pytest.mark.switches(TITLE_KIND_SHADOW_ENABLED=True)
def test_a_why_moving_pass_is_recorded_with_the_7b_fields():
    out = _screen("Why Marvell Stock Is Moving With Nvidia Fueled AI Chip Optimism", _reply(True, True))
    rec = out["provenance"]["title_kind"]
    assert rec["title_kind"] == "why_moving" and rec["direction"] is None
    assert rec["screener_relevant"] is True and rec["relevant"] is True and rec["new_fact"] is True
    assert rec["names_ticker"] is True and rec["model"] == config.SCREENER_MODEL
    assert rec["override"] is None and rec["title_tone"] == "neutral"
    assert rec["patterns_sha"] == title_kind.patterns_sha() and rec["version"] == 1
    assert "title_kind" not in out


@pytest.mark.switches(TITLE_KIND_SHADOW_ENABLED=True)
def test_a_held_override_keeps_the_screeners_own_relevance():
    out = _screen("Susquehanna Cut Its Marvell Target to $225 From $300", _reply(False, False), held=True)
    rec = out["provenance"]["title_kind"]
    assert out["relevant"] is True and rec["override"] == "held_negative_or_rating"
    assert rec["screener_relevant"] is False and rec["relevant"] is True
    assert (rec["title_kind"], rec["direction"]) == ("rating_action", "down")


@pytest.mark.switches(TITLE_KIND_SHADOW_ENABLED=True)
def test_a_keyword_fallback_screen_names_the_model():
    rec = _screen("Why Is Marvell Technology Stock Falling 5% Today?", None)["provenance"]["title_kind"]
    assert rec["model"] == "keyword_fallback" and rec["new_fact"] is None


@pytest.mark.switches(TITLE_KIND_SHADOW_ENABLED=True)
def test_other_titles_get_none():
    out = _screen("Marvell signs a supply deal with Amazon", _reply(True, True))
    assert out["provenance"]["title_kind"] is None


@pytest.mark.parametrize("reply", [_reply(True, True), _reply(False, False), None])
@pytest.mark.parametrize("held", [False, True])
def test_the_screen_is_the_same_with_the_record_on_or_off(reply, held):
    title = "Marvell: Don't Fight The Market; Sell (Rating Downgrade)"
    with patch.object(config, "TITLE_KIND_SHADOW_ENABLED", True):
        on = _screen(title, reply, held=held)
    with patch.object(config, "TITLE_KIND_SHADOW_ENABLED", False):
        off = _screen(title, reply, held=held)
    assert off["provenance"].pop("title_kind") is None
    assert on["provenance"].pop("title_kind")["title_kind"] == "rating_action"
    assert on == off


def test_the_screener_prompt_does_not_carry_it():
    assert "title_kind" not in screener._SCREENER_PROMPT and "why_moving" not in screener._SCREENER_PROMPT


@pytest.mark.switches(TITLE_KIND_SHADOW_ENABLED=True)
def test_never_raises():
    with patch("agents.title_kind.classify", side_effect=ValueError("boom")):
        assert screener._title_kind_record({}, "MRVL", "Why Did Alphabet Stock Move?", True) == {
            "error": "ValueError"}


# ── readout ─────────────────────────────────────────────────────────────────

def _row(d, signal, title, override=None, new_fact=None, tone="neutral", names=True,
         rec="absent"):
    return (d, signal, override, new_fact, tone, names, rec != "absent",
            None if rec == "absent" else rec, title)


def test_readout_counts_by_kind_direction_and_tone():
    why = "Why Is Marvell Technology Stock Falling 5% Today?"
    cut = "Susquehanna Cut Its Marvell Target to $225 From $300"
    rec_why = {"title_kind": "why_moving", "direction": None, "names_ticker": True, "new_fact": True}
    rows = [
        _row("2026-11-25", "SCREENED_IN", "x", rec=rec_why),                        # recorded pass
        _row("2026-11-25", "SCREENED_OUT", "y", rec=None, tone="pos"),              # recorded, no kind
        _row("2026-11-24", "SCREENED_OUT", why, tone="neg"),                         # derived
        _row("2026-11-24", "SCREENED_IN", why, new_fact=True, tone="neg"),
        _row("2026-11-24", "SCREENED_IN", cut, override="held_negative_or_rating", tone="neg"),
        _row("2026-11-24", "SCREENED_OUT", cut, names=False, tone="neg"),           # not own-ticker
    ]
    kinds, tones = ro.tally(rows, title_kind.classify)
    assert dict(kinds[("2026-11-25", "why_moving", "-")]) == {
        "screens": 1, "recorded": 1, "passed": 1, "overridden": 0, "passed_new_fact": 1}
    w = kinds[("2026-11-24", "why_moving", "down")]
    assert (w["screens"], w["passed"], w["passed_new_fact"], w["derived"]) == (2, 1, 1, 2)
    c = kinds[("2026-11-24", "rating_action", "down")]
    assert (c["screens"], c["passed"], c["overridden"]) == (1, 0, 1)
    t = tones[("2026-11-24", "neg")]
    assert (t["screens"], t["passed"], t["overridden"]) == (4, 1, 1)
    assert tones[("2026-11-25", "pos")]["screens"] == 1
    all_kinds, _ = ro.tally(rows, title_kind.classify, all_items=True)
    assert all_kinds[("2026-11-24", "rating_action", "down")]["screens"] == 2
    text = ro.readout(kinds, tones)
    assert "| 2026-11-24 | why_moving | down | 2 | 1 | 50% | 1 | 0 | 0 | 2 |" in text
    assert "| 2026-11-24 | neg | 4 | 1 | 25% | 1 |" in text


def test_readout_loads_the_module_from_its_checkout():
    mod = ro._load_title_kind()
    assert mod.classify("Why Did Alphabet Stock Move?")["title_kind"] == "why_moving"


def test_readout_refuses_other_ports(monkeypatch, capsys):
    monkeypatch.setenv("SUPABASE_PORT", "5432")
    assert ro.main([]) == 2
    assert "6543" in capsys.readouterr().err
