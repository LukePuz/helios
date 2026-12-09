"""Screen provenance held_own_name_shadow (audit 2026-12-08 11:23 #4): a held
name's screened-out own-name item and its material-news words. Record only.
No DB, no network."""
from unittest.mock import patch

from agents import screener

WL = {"IONQ": {"company": "IonQ"}, "ANET": {"company": "Arista Networks"},
      "NVDA": {"company": "Nvidia"}}


def _run(ticker, title, held=True, result=None):
    with patch("knowledge_loader.load_watchlist", return_value=WL):
        return screener._held_own_name_record(result if result is not None else
                                              {"relevant": False, "new_fact": False},
                                              ticker, title, held)


def test_held_contract_news_screened_out_is_recorded():
    # Verbatim from celery_screen_worker.log 12-08 11:22:58 (cut in the log).
    rec = _run("IONQ", "IonQ Signs Three-Year Agreement With Notch Compute to Deploy")
    assert rec == {"title_names_company": True, "material_terms": ["signs", "agreement"],
                   "would_review_own_name": True, "would_review_material": True,
                   "new_fact": False}


def test_own_name_without_material_words():
    rec = _run("ANET", "Arista Networks Sees AI Revenue Doubling to $7 Billion in 2027")
    assert rec["would_review_own_name"] is True and rec["material_terms"] == []
    assert rec["would_review_material"] is False


def test_another_companys_title_is_not_own_name():
    rec = _run("NVDA", "Citi's Tyler Radke Still Sees $270 for Oracle Even After Cut")
    assert rec["title_names_company"] is False and rec["would_review_own_name"] is False
    assert rec["would_review_material"] is False


def test_none_unless_held_and_still_screened_out():
    assert _run("IONQ", "IonQ Signs Agreement", held=False) is None
    assert _run("IONQ", "IonQ Signs Agreement", result={"relevant": True}) is None


def test_terms_dedupe_cap_and_word_boundaries():
    rec = _run("IONQ", "IonQ signs deal, signs deal again: orders, contracts, awarded, approval, launches")
    assert rec["material_terms"] == ["signs", "deal", "orders", "contracts", "awarded"]
    assert _run("IONQ", "IonQ ordering design ideal")["material_terms"] == []


def test_never_raises():
    with patch("agents.screener._title_names_ticker", side_effect=RuntimeError("x")):
        assert screener._held_own_name_record({"relevant": False}, "IONQ", "t", True) == {"error": "RuntimeError"}
