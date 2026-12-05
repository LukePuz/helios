"""Record-only wider-tone would-override (agents/screener.py:_wider_tone_record,
roadmap 04eg): for a held name's item still screened out after the
held-negative override, would the override have fired with the candidate
words (config.TONE_NEG_WIDER_CANDIDATES) added to the tone list? The tone
list, title_tone, the override and its cooldown keys are unchanged; and
scripts/wider_tone_readout.py."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

import config
from agents import screener
from scripts import wider_tone_readout as ro

_NO = '{"relevant": false, "urgency": "eod", "reason": "Recap piece without specific new factual information."}'
IONQ = "Quantum Computing Stocks Slip Pre-Market As IonQ Gains Fade"


def _screen(title, source="news", held=True, reply=_NO, ticker="IONQ", **event):
    with patch("agents.screener._call_ollama", return_value=reply), patch("feed.emit"), \
         patch("db.get_position_stop", return_value={"entry_price": 1.0} if held else None):
        return screener.screen({"ticker": ticker, "source": source, "title": title, "text": "x",
                                **event})


def _rec(title, source="news", held=True, result=None, ticker="IONQ"):
    return screener._wider_tone_record(result if result is not None else {"relevant": False},
                                       ticker, source, title, held)


# ------------------------------------------------------------ candidate list

def test_no_candidate_is_matched_by_the_live_tone_lists():
    for w in config.TONE_NEG_WIDER_CANDIDATES:
        assert screener._TONE_NEG.search(w) is None, w
        assert screener._TONE_POS.search(w) is None, w


def test_candidates_are_lower_case_and_listed_once():
    c = config.TONE_NEG_WIDER_CANDIDATES
    assert len(c) == len(set(c))
    assert all(w == w.lower().strip() and w for w in c)
    assert {"slip", "slipped", "fell", "sell-off", "short report"} <= set(c)


def test_the_live_tone_list_and_its_sha_are_unchanged():
    assert screener.TONE_SHA == "754acfa7a73d"
    assert screener.title_tone("Shares slip") == "neutral"
    assert screener.title_tone(IONQ) == "pos"


# ------------------------------------------------------------ the record

def test_the_ionq_slip_headline_is_a_would_override():
    r = _rec(IONQ)
    assert r["title_tone"] == "pos"
    assert r["matched"] == ["slip"]
    assert r["wider_tone"] == "mixed"
    assert r["would_override_wider_tone"] is True
    assert r["cooldown_active"] is False
    assert r["override_skipped"] is None
    assert r["source"] == "news"
    assert r["version"] == screener.WIDER_TONE_VERSION
    assert len(r["candidates_sha"]) == 12


def test_matching_is_whole_word_case_insensitive_and_phrases_take_any_space():
    r = _rec("IonQ SLIPPED as Short\n Report and sell-off weigh; tanker rates steady")
    assert r["matched"] == ["slipped", "short report", "sell-off"]
    assert r["wider_tone"] == "neg"
    assert r["would_override_wider_tone"] is True
    r = _rec("Tanker and diver stocks at a conference")
    assert r["matched"] == []
    assert r["would_override_wider_tone"] is False


def test_a_word_is_listed_once_in_first_seen_order():
    assert _rec("Fell, then slipped, then fell again")["matched"] == ["fell", "slipped"]


def test_a_neutral_title_records_false():
    r = _rec("IonQ to present at conference")
    assert r["title_tone"] == "neutral"
    assert r["wider_tone"] == "neutral"
    assert r["would_override_wider_tone"] is False
    assert r["cooldown_active"] is None


def test_a_title_the_live_list_already_reads_negative_is_not_a_would_override():
    """The override's cooldown skip: the live tone already sufficed."""
    r = _rec("IonQ shares tumble and slip", result={"relevant": False, "override_skipped": "cooldown"})
    assert r["title_tone"] == "neg"
    assert r["matched"] == ["slip"]
    assert r["would_override_wider_tone"] is False
    assert r["override_skipped"] == "cooldown"


def test_a_rating_is_never_a_would_override():
    """A rating overrides on any tone; one still screened out was a cooldown skip."""
    r = _rec("Firm downgraded IONQ as shares slip", source="analyst_ratings")
    assert r["matched"] == ["downgraded", "slip"]
    assert r["would_override_wider_tone"] is False


def test_none_unless_held_and_screened_out_and_switched_on(monkeypatch):
    assert _rec(IONQ, held=False) is None
    assert _rec(IONQ, result={"relevant": True}) is None
    monkeypatch.setattr(config, "TONE_WIDER_SHADOW_ENABLED", False)
    assert _rec(IONQ) is None


def test_cooldown_active_reads_the_headline_key_and_never_sets_it():
    import stop_lock
    r = stop_lock._redis()
    assert _rec(IONQ)["cooldown_active"] is False
    assert r.exists("helios:held_override:IONQ:headline") == 0     # the record set nothing
    r.set("helios:held_override:IONQ:headline", "1", nx=True, ex=4 * 3600)
    assert _rec(IONQ)["cooldown_active"] is True
    r.set("helios:held_override:IONQ:rating", "1", nx=True, ex=4 * 3600)
    assert _rec(IONQ, ticker="NOW")["cooldown_active"] is False     # per ticker


def test_an_unreadable_redis_gives_none(monkeypatch):
    import stop_lock
    monkeypatch.setattr(stop_lock, "_redis", lambda: (_ for _ in ()).throw(ConnectionError("x")))
    r = _rec(IONQ)
    assert r["would_override_wider_tone"] is True
    assert r["cooldown_active"] is None


def test_swallows_its_own_errors():
    class Bad(dict):
        def get(self, *a):
            raise ValueError("boom")
    assert _rec(IONQ, result=Bad()) == {"error": "ValueError"}


# ------------------------------------------------------------ in the screen

def test_the_screen_records_it_and_the_decision_is_unchanged():
    on = _screen(IONQ)
    rec = on["provenance"]["would_override_wider_tone"]
    assert rec["would_override_wider_tone"] is True
    assert on["provenance"]["title_tone"] == "pos"
    with patch.object(screener, "_wider_tone_record", return_value=None):
        off = _screen(IONQ, ticker="QBTS")
    assert off["provenance"]["would_override_wider_tone"] is None
    for k in ("relevant", "urgency", "reason", "model_used", "override", "override_skipped"):
        assert on.get(k) == off.get(k), k
    assert on["relevant"] is False
    assert on["provenance"]["prompt_template_sha"] == off["provenance"]["prompt_template_sha"]


def test_after_a_live_headline_override_the_next_item_reads_cooldown_active():
    first = _screen("IonQ shares tumble on dilution")
    assert first["override"] == "held_negative_or_rating"
    assert first["provenance"]["would_override_wider_tone"] is None     # it passed
    r = _screen("IonQ slipped again in late trade")
    assert r["relevant"] is False
    assert r.get("override_skipped") is None                             # tone neutral: no try
    rec = r["provenance"]["would_override_wider_tone"]
    assert rec["would_override_wider_tone"] is True
    assert rec["cooldown_active"] is True


def test_unheld_items_carry_none():
    r = _screen(IONQ, held=False)
    assert r["provenance"]["would_override_wider_tone"] is None


# ------------------------------------------------------------ the readout

T0 = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)      # 10:00 ET


def _row(i, ticker, minutes, would=True, cooldown=False, matched=("slip",)):
    return {"id": i, "ticker": ticker, "ts": T0 + timedelta(minutes=minutes),
            "rec": {"would_override_wider_tone": would, "cooldown_active": cooldown if would else None,
                    "matched": list(matched) if would else []}}


def test_replay_suppresses_inside_four_hours_of_a_fire_per_ticker():
    ev = [{"ticker": "IONQ", "ts": T0, "kind": "override", "id": None},
          {"ticker": "IONQ", "ts": T0 + timedelta(hours=1), "kind": "would", "id": 1},
          {"ticker": "IONQ", "ts": T0 + timedelta(hours=4, minutes=1), "kind": "would", "id": 2},
          {"ticker": "IONQ", "ts": T0 + timedelta(hours=5), "kind": "would", "id": 3},
          {"ticker": "QBTS", "ts": T0 + timedelta(hours=1), "kind": "would", "id": 4}]
    assert ro.replay(ev) == {1, 3}


def test_an_override_at_the_same_moment_is_applied_first():
    ev = [{"ticker": "IONQ", "ts": T0, "kind": "would", "id": 1},
          {"ticker": "IONQ", "ts": T0, "kind": "override", "id": None}]
    assert ro.replay(ev) == {1}


def test_summarise_counts_per_day():
    rows = [_row(1, "IONQ", 0), _row(2, "IONQ", 30, cooldown=True, matched=("slip", "fell")),
            _row(3, "QBTS", 60, would=False), _row(4, "RGTI", 90),
            {"id": 5, "ticker": "X", "ts": T0, "rec": {"error": "ValueError"}}]
    s = ro.summarise(rows, overrides=[{"ticker": "RGTI", "ts": T0}])
    d = s["days"]["2026-11-24"]
    assert d["recorded"] == 4
    assert d["record_error"] == 1
    assert d["would_override"] == 3
    assert d["cooldown_key_live"] == 1
    assert d["cooldown_replay"] == 2          # IONQ #2 after #1, RGTI after its live override
    assert d["would_fire"] == 1
    assert s["words"]["2026-11-24"] == {"slip": 3, "fell": 1}
    assert s["tickers"]["2026-11-24"] == {"IONQ": 2, "RGTI": 1}
    text = ro.render(s)
    assert "| 2026-11-24 | 4 | 3 | 1 | 2 | 1 | 0 | 1 |" in text
    assert "| 2026-11-24 | slip | 3 |" in text
    assert "$" not in text


def test_days_are_et_days():
    late = {"id": 1, "ticker": "IONQ", "ts": datetime(2026, 11, 25, 3, 0, tzinfo=timezone.utc),
            "rec": {"would_override_wider_tone": False}}
    assert list(ro.summarise([late], [])["days"]) == ["2026-11-24"]


def test_readout_refuses_without_the_pooler_port(monkeypatch, capsys):
    monkeypatch.setenv("SUPABASE_PORT", "5432")
    with patch.object(ro, "_fetch") as f:
        assert ro.main(["--since", "2026-11-24"]) == 2
    assert not f.called
    assert "6543" in capsys.readouterr().err


def test_readout_main_prints_the_tables(monkeypatch, capsys):
    monkeypatch.setenv("SUPABASE_PORT", "6543")
    with patch.object(ro, "_fetch", return_value=([_row(1, "IONQ", 0)], [])) as f:
        assert ro.main(["--since", "2026-11-24", "--until", "2026-11-25"]) == 0
    assert f.call_args.args[2] == "live"
    out = capsys.readouterr().out
    assert "| 2026-11-24 | 1 | 1 | 0 | 0 | 1 | 0 | 0 |" in out


@pytest.mark.parametrize("words", [(), ("",)])
def test_an_empty_candidate_list_matches_nothing(monkeypatch, words):
    monkeypatch.setattr(config, "TONE_NEG_WIDER_CANDIDATES", words)
    r = _rec(IONQ)
    assert r["matched"] == []
    assert r["would_override_wider_tone"] is False


_TONE_FIXTURES = [
    # tests/test_screener_provenance.py's title_tone cases
    "BTIG main NOW: Buy, price target lowers to $180",
    "JP Morgan main NOW: Overweight, price target raises to $160",
    "Why is ServiceNow stock falling today",
    "Stock beats estimates but guidance cuts",
    "ServiceNow to present at conference",
    None,
    # this file's
    IONQ, "Shares slip", "IonQ shares tumble and slip", "Fell, then slipped, then fell again",
    "Tanker and diver stocks at a conference", "",
    # tests/test_held_override_ticker.py's
    "Dollar slumps as yen surges after weak data", "Nvidia shares slump after weak guidance",
]


@pytest.mark.parametrize("title", _TONE_FIXTURES)
def test_with_no_candidates_the_wider_tone_is_title_tone(monkeypatch, title):
    """title_tone is the two word lists and nothing else, so the record's own
    recompute must equal it once the candidate list is empty."""
    monkeypatch.setattr(config, "TONE_NEG_WIDER_CANDIDATES", ())
    r = _rec(title)
    assert r["title_tone"] == screener.title_tone(title)
    assert r["wider_tone"] == screener.title_tone(title)
    assert r["would_override_wider_tone"] is False


# ------------------------------------------- price-level terms (roadmap 04f5)

ANET = "Arista Networks Inc Stock (ANET) Moved Down by 5.85% on Nov 25: What Investors Need To Know"
IONQ_LOW = "Ionq stock hits 52-week low at 20.51 USD By Investing.com - Investing.com Canada"


def test_the_11_25_anet_and_ionq_headlines_are_would_overrides():
    a = _rec(ANET, ticker="ANET")
    assert a["title_tone"] == "neutral" and a["matched"] == ["moved down"]
    assert a["would_override_wider_tone"] is True
    b = _rec(IONQ_LOW)
    assert b["title_tone"] == "neutral" and b["matched"] == ["52-week low"]
    assert b["would_override_wider_tone"] is True


def test_both_52_week_spellings_and_new_lows_match():
    assert _rec("Stock at a 52 week low")["matched"] == ["52 week low"]
    assert _rec("Shares sink to 52-week lows")["matched"] == ["52-week lows"]
    assert _rec("Shares sink to 52 week lows")["matched"] == ["52 week lows"]
    assert _rec("Stock sets a new low")["matched"] == ["new low"]
    assert _rec("Chip names hit new lows")["matched"] == ["new lows"]


def test_bare_down_matches_a_market_recap_and_is_recorded():
    r = _rec("Dow down 300 points")
    assert r["matched"] == ["down"] and r["would_override_wider_tone"] is True


def test_down_is_whole_word_only():
    for title in ("Shutdown risk eases", "Downtown lease signed", "Touchdown for the launch"):
        assert _rec(title)["matched"] == [], title


def test_the_candidates_sha_moved_with_the_new_terms():
    sha = _rec(ANET, ticker="ANET")["candidates_sha"]
    assert sha == "e819ca37930d"         # insider regex with guards + planned label (04gw)
    assert sha not in ("66e2941ad893",    # 99, unguarded insider regex (batch-1204 b17b2a83, never loaded)
                       "89152d26b32f",    # 108 words, fixed insider phrases (batch-1204 0e9c8afe, never loaded)
                       "5b5f067b7af1",    # 98 words, hearing words, no bare "selling" (live 12-04)
                       "557135302653",    # with bare "selling" (batch-1203 976c3a0f, never loaded)
                       "f22095f55eed",    # 91 words, with the credit-rating words (live 12-03)
                       "59c175959789",    # the 59-word list (058c850)
                       "1c18d86519c4",    # 67 words, with the price-level terms (6d29b28)
                       "d31777f6ed6a",    # 79 words, with the selloff words (4911396)
                       "39938b3fd694")    # 86 words, with the legal words (e88df69)
    assert len(config.TONE_NEG_WIDER_CANDIDATES) == 100
    assert "selling" not in config.TONE_NEG_WIDER_CANDIDATES


@pytest.mark.parametrize("title", [
    "Nvidia CEO Grilled: 'Our national security was jeopardized'",
    "Nvidia's Huang faces bruising questions in chip smuggling case",
])
def test_the_12_03_hearing_and_insider_titles_match(title):
    assert screener.title_tone(title) == "neutral"
    assert _rec(title)["matched"], title


def test_the_11_25_titles_route_exactly_as_before():
    for title, ticker in ((ANET, "ANET"), (IONQ_LOW, "IONQ")):
        r = _screen(title, ticker=ticker)
        assert not r["relevant"] and r.get("override") is None
        assert r["provenance"]["would_override_wider_tone"]["would_override_wider_tone"] is True
        assert screener.title_tone(title) == "neutral"


# ---------------------------------------------- selloff words (roadmap 04f6)

UNRAVEL = "The $2 trillion chip rally is unraveling"
FIZZLE = "Nvidia leads tech sell-off as Huang comeback rally fizzles"


def test_a_rally_unraveling_reads_pos_live_and_mixed_wide():
    r = _rec(UNRAVEL, ticker="NVDA")
    assert r["title_tone"] == "pos"           # "rally" is in _TONE_POS
    assert r["matched"] == ["unraveling"]
    assert r["wider_tone"] == "mixed"
    assert r["would_override_wider_tone"] is True


def test_a_fizzling_rally_matches_both_candidates():
    r = _rec(FIZZLE, ticker="NVDA")
    assert r["title_tone"] == "pos"
    assert r["matched"] == ["sell-off", "fizzles"]
    assert r["would_override_wider_tone"] is True


def test_the_selloff_words_are_listed_and_whole_word():
    assert {"unravel", "unravels", "unraveling", "unravelling", "unraveled", "fizzle",
            "fizzles", "fizzled", "fizzling", "meltdown", "rout", "routs"} <= set(
                config.TONE_NEG_WIDER_CANDIDATES)
    assert _rec("Chip stocks in a meltdown")["matched"] == ["meltdown"]
    assert _rec("Bond rout deepens")["matched"] == ["rout"]
    for title in ("Router maker sees routine demand", "New route opens"):
        assert _rec(title)["matched"] == [], title


def test_the_unraveling_title_routes_exactly_as_before():
    r = _screen(UNRAVEL, ticker="NVDA")
    assert not r["relevant"] and r.get("override") is None
    assert r["provenance"]["would_override_wider_tone"]["would_override_wider_tone"] is True


# ----------------------------------------- legal and scandal words (roadmap 04f9)

SCANDAL = "The Nvidia Scandal Set Off a Chip Crackdown"
SUED = "Palo Alto Networks sued over alleged accounting fraud"


def test_the_11_25_nvda_and_panw_headlines_are_would_overrides():
    a = _rec(SCANDAL, ticker="NVDA")
    assert a["title_tone"] == "neutral" and a["matched"] == ["scandal", "crackdown"]
    assert a["wider_tone"] == "neg" and a["would_override_wider_tone"] is True
    b = _rec(SUED, ticker="PANW")
    assert b["title_tone"] == "neutral" and b["matched"] == ["sued", "fraud"]
    assert b["would_override_wider_tone"] is True


def test_the_legal_words_are_listed_and_whole_word():
    assert {"sued", "sues", "fraud", "accused", "accuses", "scandal", "crackdown"} <= set(
        config.TONE_NEG_WIDER_CANDIDATES)
    assert _rec("Regulator sues the chipmaker")["matched"] == ["sues"]
    assert _rec("CEO accused of misleading investors")["matched"] == ["accused"]
    for title in ("Suede maker lists shares", "Fraudsters target retail apps",
                  "Scandalous pricing claim denied"):
        assert _rec(title)["matched"] == [], title


def test_the_scandal_title_routes_exactly_as_before():
    r = _screen(SCANDAL, ticker="NVDA")
    assert not r["relevant"] and r.get("override") is None
    assert r["provenance"]["would_override_wider_tone"]["would_override_wider_tone"] is True


# --------------------------------- credit-rating words (audit 2026-11-26-0853 #5)

MOODYS_NEG = "Moody’s Says Jensen Huang’s Exit Is “Credit Negative” for Nvidia"   # (row)
SP_WARNING = "Does S&P's Credit Warning Matter For Nvidia Stock?"                          # (row) 105511
SP_CUT = ("Nvidia Makes A Record $115.8 Billion In Revenue. Now S&P Warns Its Credit Rating "
          "Could Be Cut In 90 Days.")                                                     # (row) 105483


def test_the_moodys_credit_negative_title_is_a_would_override():
    r = _rec(MOODYS_NEG, ticker="NVDA")
    assert r["title_tone"] == "neutral" and r["matched"] == ["credit negative"]
    assert r["wider_tone"] == "neg" and r["would_override_wider_tone"] is True


def test_the_two_11_26_sp_titles_read_as_before():
    # 105511 already matched "warning"; 105483 already read negative live.
    a = _rec(SP_WARNING, ticker="NVDA")
    assert a["title_tone"] == "neutral" and a["matched"] == ["warning"]
    assert a["would_override_wider_tone"] is True
    b = _rec(SP_CUT, ticker="NVDA")
    assert b["title_tone"] == "neg" and b["matched"] == []
    assert b["would_override_wider_tone"] is False


def test_the_credit_words_are_listed_and_whole_word():
    assert {"creditwatch", "credit watch", "credit negative", "credit-negative",
            "outlook to negative"} <= set(config.TONE_NEG_WIDER_CANDIDATES)
    assert _rec("S&P places Acme on CreditWatch negative")["matched"] == ["creditwatch"]
    assert _rec("Acme on Credit Watch")["matched"] == ["credit watch"]
    assert _rec("Fitch revises Acme outlook to negative")["matched"] == ["outlook to negative"]
    assert _rec("Moody's calls it credit-negative")["matched"] == ["credit-negative"]
    for title in ("Credit card rewards grow", "Tax credit watchdog weighs in",
                  "Acme credit facility renewed", "Outlook to remain negative-free"):
        assert _rec(title)["matched"] == [], title


def test_the_credit_negative_title_routes_exactly_as_before():
    r = _screen(MOODYS_NEG, ticker="NVDA")
    assert not r["relevant"] and r.get("override") is None
    assert r["provenance"]["would_override_wider_tone"]["would_override_wider_tone"] is True



# Verbatim titles from logs/celery_screen_worker.log, 12-02/12-03 (the log
# cuts each at 60 characters), not paraphrases.
INSIDER_TITLES = [
    "Arista\u2019s CEO Is Selling Another $60 Million of Stock - 24/7 ",
    "A Palo Alto Networks Director Just Sold 30% of His Direct St",
    "A Palo Alto Networks (PANW) director sold 47,500 shares on N",
    "A Visa (V) officer proposes selling 6,902 shares from perfor",
    "CEO Kevin K. Engel sold 1,000 Amkor Technology (AMKR) shares",
    "Coherent (COHR) CTO Eng sold 607 shares for $152K at $250.00",
    "CrowdStrike CEO Sold Stock\u2014but Just Missed the Quantum-Trigg",
    "Insider Selling: Vertiv (NYSE:VRT) Director Sells 15,287 Sha",
    "Oklo chief product officer sells $45,641 in common stock By ",
    "Oklo co-founder Caroline Cochran sells $1.84 million in stoc",
    "RKLB Stock Slips Overnight: Rocket Lab CFO Files To Sell $7.",
    "Visa (NYSE:V) CEO Sells $2,517,437.50 in Stock - MarketBeat",
]


@pytest.mark.parametrize("title", INSIDER_TITLES)
def test_real_insider_sale_titles_are_recorded(title):
    assert "insider sale" in _rec(title)["matched"], title


@pytest.mark.parametrize("title", [
    "Amazon Is Selling Its First Convertible Bonds",
    "Nvidia sells out of Blackwell chips",
    "Investors keep selling chip stocks into the close",
    # Verbatim screen-log titles the unguarded regex matched (audit 2026-12-04 01:23 #3).
    "Binance founder CZ says crypto exchange didn't sell any Spac",
    "CoreWeave (CRWV) CEO Cancels Plan to Sell Company Stock - Ti",
    "CoreWeave Earnings Top Views. CEO Touts Pricing Power, Sold ",
    "CoreWeave Outlook Spurs AI Stock Rally. CEO Touts Sold Out C",
    "Ripple\u2019s CEO Says Investors Sold XRP and Bitcoin to Buy Anth",
])
def test_company_and_market_selling_is_not_an_insider_sale(title):
    assert "insider sale" not in _rec(title)["matched"], title


def test_the_label_is_recorded_once():
    assert _rec("Insider Selling: Vertiv Director Sells shares")["matched"].count("insider sale") == 1


@pytest.mark.parametrize("title", [
    "KLA (KLAC) CEO sells shares at $149.02 under a prearranged t",
    "Datadog (DDOG) CTO sells shares under a trading plan dated J",
    "Oklo officer Ryan Webster sells $3,068 in stock to cover tax",
    "A Visa (V) officer proposes selling 6,902 shares from perfor",
    "RKLB Stock Slips Overnight: Rocket Lab CFO Files To Sell $7.",
])
def test_planned_sales_carry_both_labels(title):
    m = _rec(title)["matched"]
    assert "insider sale" in m and "insider sale (planned)" in m, title


def test_a_discretionary_sale_is_not_planned():
    m = _rec("Arista\u2019s CEO Is Selling Another $60 Million of Stock - 24/7 ")["matched"]
    assert m == ["insider sale"]


# insider_subject_match (audit 2026-12-04 03:23 #3): verbatim screen-log titles.
_WL = {"NVDA": {"company": "NVIDIA"}, "ANET": {"company": "Arista Networks"}}


@pytest.mark.parametrize("ticker,title,expected", [
    ("NVDA", "Anthropic stock falls below IPO price; CEO sells $280 millio", False),
    ("NVDA", "Nvidia director sold nearly $1B in stock weeks before the Je", True),
    ("ANET", "Arista’s CEO Is Selling Another $60 Million of Stock - 24/7 ", True),
    ("ANET", "Arista Networks (NYSE:ANET) CEO Sells 13,811 Shares of Stock", True),
])
def test_insider_subject_match(ticker, title, expected):
    from unittest.mock import patch
    with patch("knowledge_loader.load_watchlist", return_value=_WL):
        r = _rec(title, ticker=ticker)
    assert "insider sale" in r["matched"] and r["insider_subject_match"] is expected


def test_no_subject_stamp_without_an_insider_match():
    assert _rec("Nvidia shares slide on export curbs", ticker="NVDA")["insider_subject_match"] is None
