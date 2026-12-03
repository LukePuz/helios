"""agents/filing_lag.py: the filing-lag title tag (audit 2026-11-26-1453 #3),
and provenance.filing_lag_tag on every screen. Titles are live screener
titles (dollar figures shown as $X)."""
from __future__ import annotations

import hashlib
from unittest.mock import patch

import pytest

import config
from agents import filing_lag, screener

# The audit's examples (signal ids; 105964 is 105968's SCREENED_IN row).
AUDIT_FIXTURE = {
    105968: "Billionaire John Overdeck’s former fund, Two Sigma Raised Its Nvidia Stake 67% to $X",
    98082: "Billionaire Dan Loeb Exited Amazon and Opened $X in Meta, Nvidia and Microsoft Stakes",
    98079: "Billionaire Dan Loeb Exited Amazon and Opened $X in Meta, Nvidia and Microsoft Stakes",
    83049: "NVIDIA Corporation $NVDA Stock: Affinity Capital Advisors LLC Grows Holdings - MarketBeat",
    82318: "NVIDIA Corporation $NVDA Stock Holdings Raised by Perpetual Ltd - MarketBeat",
}

THIRTEEN_F = [
    ("Meta Platforms, Inc. $META Stock: Cullinan Associates Inc. Lowers Stake - MarketBeat", "fund_verb_stake"),
    ("Salesforce Inc. $CRM Stock Holdings Boosted by Csenge Advisory Group - MarketBeat", "holdings_by"),
    ("Oracle Corporation $ORCL Stock Position Increased by Philadelphia Trust Co. - MarketBeat", "holdings_by"),
    ("Meta Platforms, Inc. $META Stock Sold by SVB Wealth LLC - MarketBeat", "holdings_by"),
    ("Snowflake Inc. $SNOW Shares Sold by EP Wealth Advisors LLC - MarketBeat", "shares_by"),
    ("Marshall Wace LLP Sells 122,720 Shares of Cloudflare, Inc. $NET - MarketBeat", "n_shares_of"),
    ("Entropy Technologies LP Buys New Position in International Business Machines Corporation $IBM - MarketBeat",
     "new_position"),
    ("Bill Ackman’s Next 13F Is Due Monday. Here’s What to Watch", "13f_form"),
    ("Glenview ups stakes in Meta, Teva; cuts CVS, Block in Q3; exits DKS, STM (META:NASDAQ) - Seeking Alpha",
     "fund_verb_stakes_in"),
    ("George Soros's fund raises stake in Intel, adds IREN, exits Reddit among Q3 moves (INTC:NASDAQ) - Seeking Alpha",
     "quarter_moves"),
    ("Inside Cathie Wood’s Portfolio: Every Move She Made in the Third Quarter", "every_move"),
    ("Bill Ackman Just Sold 35% of His Microsoft Stake", "possessive_stake"),
    ("Stanley Druckenmiller dumps entire $X Alphabet stake to buy gold mining stock", "possessive_stake"),
    ("Billionaire David Tepper Dumped Appaloosa's Stake in AMD and Broadcom and Piled Into an AI Stock",
     "possessive_stake"),
    ("Coatue Builds $X Salesforce Stake, Its Biggest New Bet, as the Stock Sinks 17%", "opened_stake"),
    ("Leopold Aschenbrenner’s Situational Awareness Reports 92% Drop in Holdings, Exits Micron Stake - The Globe "
     "and Mail", "exits_stake"),
    ("Ken Fisher and 14 Other Big Funds Sold Lumentum Last Quarter, While 18 Bought. Who’s Right?", "last_quarter"),
    ("Marvell Stock Rises as Citadel Discloses 729% Stake Boost, Slashes SpaceX, Amazon - Benzinga",
     "disclosed_stake"),
    ("An 8.66 million-share stake in Intuitive Machines (LUNR) is reported by State Street. - Stock Titan",
     "disclosed_stake"),
    ("Google’s Parent Now Holds a $X Qualcomm Stake That Wasn’t in Its June Filing", "stake_filing"),
    ("Seagate Stocks Fall 1.6% as Druckenmiller Filing Shows Stake Nearly Tripled Before Slide", "filing_shows"),
    ("Move Over, Amazon! Billionaire David Tepper of Appaloosa Has a New No. 1 Holding.", "top_holding"),
    ("FMR LLC Trims Marvell Technology Inc (MRVL) Stake -- Shares Look 21% Overvalued on GF Value - GuruFocus",
     "fund_verb_stake"),
    ("Fund Update: 59,726 MASTERCARD (MA) shares added to BRADLEY FOSTER & SARGENT INC|CT portfolio - Quiver "
     "Quantitative", "shares_added_to"),
]

INSIDER = [
    "KLA (NASDAQ:KLAC) CEO Sells 72,014 Shares of Stock - MarketBeat",
    "Insider Selling: Cloudflare (NYSE:NET) Director Sells 5,000 Shares of Stock - MarketBeat",
    "Under a preset trading plan, Todd M. Duchene sold 10,000 shares of Core Scientific (CORZ). - Stock Titan",
    "Lumentum Holdings (LITE) CEO Hurlston sold 548 shares for $X at $X under a 10b5-1 plan - Quantisnow",
    "A director buys 3,000 nVent Electric (NVT) shares, bringing his direct holdings to 19,853. - Stock Titan",
    "A Borr Drilling Insider Raised His Stake 22% in One Day",
    "Through a 401(k), Toby W. Smith acquired 86 shares of BWX Technologies (BWXT). - Stock Titan",
]

# Live titles the patterns must leave alone: company names, idioms, ETF
# flows, a company's own investment, a buyback, an opinion piece.
UNTAGGED = [
    "Arm Holdings plc (ARM) Is Down 63%: Why the Stock Could Rebound in 2027",
    "CrowdStrike Holdings (CRWD) Agreed $X All Stock Cybersecurity Deal",
    "NFL's Thanksgiving Boom Raises Stakes for Disney, Netflix",
    "XPeng Raises Stakes for Tesla Stock Investors' Big Growth Bet",
    "A high-stakes week for tech: Anthropic IPO and Nvidia earnings",
    "Bill Ackman's Microsoft Bet Has More at Stake Than It Seems",
    "57 ETFs Add to NVIDIA (NVDA) Holdings on Nov. 9",
    "Alphabet Stocks Decline 3.1% as $X Anthropic Buy Lifts Stake Before IPO",
    "Alphabet Stocks Rise 3.41% as Anthropic IPO Puts a Price on Google's 13.4% Stake",
    "Jim Cramer: Amazon Could Sell Its Anthropic Stake and Say “Our CapEx Is Paid For.” Does the Math Work?",
    "Dow Jones Futures Fall; Trump Says 'Not Too Late' For U.S. To Take Nvidia Stake",
    "Trump's Nvidia stake grew to as much as $X, Washington Post reports",
    "Is GEV Boosting Its Position in the Global Power Infrastructure Market? - Zacks Investment Research",
    "Trade Desk Stock Boosted by Wall Street Optimism Following Earnings Beat",
    "Berkshire Hathaway’s Greg Abel Bought Back a Record $X of Stock Last Quarter. Here’s Why That Pace Might Not "
    "Continue.",
    "Why I Made CoreWeave My Single Largest Holding (NASDAQ:CRWV) - Seeking Alpha",
    "Acme Forms New Holding Company to Separate Its Cloud Unit",
    "AMD Sold a Record Number of GPUs Last Quarter",
    "Here's How Many Shares of Nike You Need for $X in Yearly Dividends",
    "Nvidia signs a supply deal with Amazon",
    "",
]


@pytest.mark.parametrize("sid", sorted(AUDIT_FIXTURE))
def test_the_audits_examples_are_tagged_13f(sid):
    c = filing_lag.classify(AUDIT_FIXTURE[sid])
    assert c["tagged"] is True and c["kind"] == "13f" and c["patterns"] and c["match"]


@pytest.mark.parametrize("title,pattern", THIRTEEN_F)
def test_13f_titles(title, pattern):
    c = filing_lag.classify(title)
    assert c["tagged"] is True and c["kind"] == "13f"
    assert pattern in c["patterns"]


@pytest.mark.parametrize("title", INSIDER)
def test_insider_trades(title):
    c = filing_lag.classify(title)
    assert c["tagged"] is True and c["kind"] == "insider"


def test_congress_trades():
    c = filing_lag.classify("Lumentum (NASDAQ:LITE) Shares Acquired by Rep. Gilbert Ray Cisneros, Jr. - MarketBeat")
    assert c["tagged"] is True and c["kind"] == "congress" and c["patterns"] == ["shares_by"]


@pytest.mark.parametrize("title", UNTAGGED)
def test_untagged_titles(title):
    assert filing_lag.classify(title) == {"tagged": False, "kind": None, "patterns": [], "match": None}


def test_last_quarter_needs_a_fund_or_shares_word():
    assert filing_lag.classify("David Tepper Sold Every Broadcom Share Last Quarter")["tagged"] is True
    assert filing_lag.classify("A $X Fund Bought These 3 Stocks Last Quarter")["tagged"] is True
    assert filing_lag.classify("Apple Sold More iPhones Last Quarter")["tagged"] is False


def test_the_match_is_the_first_patterns_text_capped():
    c = filing_lag.classify(AUDIT_FIXTURE[105968])
    assert c["patterns"][0] == "possessive_stake"
    assert c["match"] == "Raised Its Nvidia Stake" and len(c["match"]) <= 80


def test_every_pattern_lists_in_order():
    c = filing_lag.classify("Leopold Aschenbrenner Sold His $X CoreWeave Stake Last Quarter. It’s Down 45%")
    names = [n for n, _ in filing_lag._PATTERNS]
    assert c["patterns"] == sorted(c["patterns"], key=names.index)


@pytest.mark.parametrize("bad", [None, 5, b"13F", ["13F"]])
def test_non_text_is_untagged(bad):
    assert filing_lag.classify(bad)["tagged"] is False


def test_classify_never_raises():
    with patch.object(filing_lag, "_COMPILED", (("x", None),)):
        c = filing_lag.classify("anything")
    assert c["tagged"] is None and c["error"] is True


def test_record_adds_new_fact_sha_and_version():
    rec = filing_lag.filing_lag_record(AUDIT_FIXTURE[83049], True)
    assert rec["new_fact"] is True and rec["version"] == 1
    assert rec["patterns_sha"] == filing_lag.patterns_sha() and len(rec["patterns_sha"]) == 12
    assert filing_lag.filing_lag_record("x", "true")["new_fact"] is None
    assert filing_lag.filing_lag_record("x", None)["new_fact"] is None


def test_patterns_sha_moves_with_a_pattern_or_condition():
    base = filing_lag.patterns_sha()
    with patch.object(filing_lag, "_PATTERNS", filing_lag._PATTERNS + (("extra", r"x"),)):
        assert filing_lag.patterns_sha() != base
    with patch.dict(filing_lag._CONDITIONS, {"extra": (None, None)}):
        assert filing_lag.patterns_sha() != base
    assert filing_lag.patterns_sha() == base


def test_pattern_names_are_unique():
    names = [n for n, _ in filing_lag._PATTERNS]
    assert len(names) == len(set(names))
    assert set(filing_lag._CONDITIONS) <= set(names)


# ── through screen() ────────────────────────────────────────────────────────

class _Redis:
    def set(self, *a, **k):
        return True


def _reply(relevant, new_fact):
    return (f'{{"relevant": {str(relevant).lower()}, "urgency": "eod", "reason": "x", '
            f'"new_fact": {str(new_fact).lower()}, "affected_tickers": ["NVDA"]}}')


def _screen(title, reply, held=False):
    with patch("agents.screener._call_ollama", return_value=reply), patch("feed.emit"), \
         patch("agents.screener._note_keyword_fallback"), \
         patch("agents.screener._log_would_bypass_post_print"), \
         patch("agents.screener._title_names_ticker", return_value=True), \
         patch("db.get_position_stop", return_value={"stop_price": 1.0} if held else None), \
         patch("stop_lock._redis", return_value=_Redis()):
        return screener.screen({"ticker": "NVDA", "source": "news", "title": title, "text": "x"})


def test_a_13f_pass_carries_the_tag_beside_new_fact():
    out = _screen(AUDIT_FIXTURE[105968], _reply(True, True))
    rec = out["provenance"]["filing_lag_tag"]
    assert rec["tagged"] is True and rec["kind"] == "13f" and rec["new_fact"] is True
    assert out["provenance"]["new_fact"] is True
    assert rec["patterns_sha"] == filing_lag.patterns_sha()
    assert "filing_lag_tag" not in out


def test_a_screened_out_title_is_tagged_too():
    rec = _screen(AUDIT_FIXTURE[82318], _reply(False, False))["provenance"]["filing_lag_tag"]
    assert rec["tagged"] is True and rec["new_fact"] is False


def test_a_keyword_fallback_screen_has_no_new_fact():
    rec = _screen(AUDIT_FIXTURE[83049], None)["provenance"]["filing_lag_tag"]
    assert rec["tagged"] is True and rec["new_fact"] is None


def test_every_other_title_gets_tagged_false():
    rec = _screen("Nvidia signs a supply deal with Amazon", _reply(True, True))["provenance"]["filing_lag_tag"]
    assert rec["tagged"] is False and rec["kind"] is None and rec["new_fact"] is True


def test_a_failing_tag_leaves_the_screen_and_its_provenance():
    title, reply = AUDIT_FIXTURE[105968], _reply(True, True)
    ok = _screen(title, reply)
    with patch("agents.filing_lag.filing_lag_record", side_effect=RuntimeError("x")):
        bad = _screen(title, reply)
    assert bad["provenance"].pop("filing_lag_tag") == {"error": "RuntimeError"}
    ok["provenance"].pop("filing_lag_tag")
    assert ok == bad


@pytest.mark.parametrize("reply", [_reply(True, True), _reply(False, False), None])
@pytest.mark.parametrize("held", [False, True])
def test_the_screen_is_the_same_without_the_record(reply, held):
    title = AUDIT_FIXTURE[83049]
    on = _screen(title, reply, held=held)
    with patch("agents.filing_lag.filing_lag_record", return_value=None):
        off = _screen(title, reply, held=held)
    assert off["provenance"].pop("filing_lag_tag") is None
    assert on["provenance"].pop("filing_lag_tag")["tagged"] is True
    assert on == off


def test_the_screener_prompt_is_unchanged():
    assert hashlib.sha256(screener._SCREENER_PROMPT.encode()).hexdigest()[:12] == "ee4bf82515e1"
    assert "filing_lag" not in screener._SCREENER_PROMPT and "13F" not in screener._SCREENER_PROMPT


def test_no_config_switch():
    assert not [k for k in vars(config) if "FILING_LAG" in k]
