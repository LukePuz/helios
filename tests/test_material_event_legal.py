"""The "legal" group in agents/material_event.TERMS (roadmap 04f9): a
lawsuit, fraud claim, restatement, subpoena or investigation in a screened
item's title, recorded on the SCREENED_OUT provenance like the other groups.
"alleged" and "allegation" are left out. Record only: the deal record reads
the deal group alone, and the screener's and analyst's templates are
unchanged. Titles marked (row) are verbatim from screened rows, 11-09..11-25."""
import pytest

from agents import analyst, material_event as me

PANW_SUED = "Palo Alto Networks sued over alleged accounting fraud claims"
PANW_ACCUSED = "Palo Alto Networks Accused by Ex-Manager of Accounting Fraud"


def _legal(title):
    groups = {t[0]: t[1] for t in me.TERMS}
    return [n for n in me.material_event_terms(title) if groups[n] == "legal"]


@pytest.mark.parametrize("title, want", [
    (PANW_SUED, ["sued", "fraud"]),          # (row) screened out 11-25 17:10
    (PANW_ACCUSED, ["fraud", "accused"]),    # (row) screened out 11-25 17:10
])
def test_the_panw_titles_match(title, want):
    assert _legal(title) == want
    rec = me.material_event_record(title)
    assert rec["material_event_groups"] == ["legal"]


# Terms come back in TERMS order, not title order.
@pytest.mark.parametrize("title, want", [
    ("Malaysia Regulator Sues Google for Nearly $150 Million Over YouTube Content", ["sues"]),  # (row)
    ("California Is Now Suing OpenAI After Its AI Agents Attacked Another Company", ["sues"]),  # (row)
    ("Shareholder Lawsuits Stall Meta's Class C Share Plan", ["lawsuit"]),                     # (row)
    ("NuScale Power (SMR) Is Facing A Securities Fraud Class Action", ["fraud", "class action"]),  # (row)
    ("California AG subpoenas Nvidia over China leak risks and investor disclosures", ["subpoena"]),  # (row)
    ("Dave, Inc. faces investigation over regulatory compliance, causing its stock to drop 18%. - Pluang",
     ["investigation"]),                                                                        # (row)
    ("Acme accuses rival of patent theft", ["accuses"]),
    ("Acme to restate three years of results", ["restatement"]),
    ("Acme restatement widens", ["restatement"]),
    ("Whistleblower says Acme hid losses", ["whistleblower"]),
    ("Acme faces class-action suit", ["class action"]),
    ("Acme hit with law-suit over fraudulent billing", ["lawsuit", "fraud"]),
])
def test_legal_terms(title, want):
    assert _legal(title) == want


@pytest.mark.parametrize("title", [
    # "alleged" / "allegation" alone no longer match
    "Nvidia Stock and AI World Rocked by CEO Jensen Huang’s Affair With Alleged Chinese Spy - Yahoo Finance UK",  # (row)
    "Can Jensen Huang stay on as Nvidia CEO amid second allegation?",                         # (row)
    "AMD falls on short-seller report of alleged China exposure - CNBC",                      # (row)
    # whole words only
    "Acme pursues growth",
    "Acme issues new shares",
    "Acme lawsuitless quarter",
    "Investigative report on chip supply",
    "Acme states its case for growth",
    "Acme reinstates dividend",
    "Suez canal delays hit shipping",
])
def test_legal_false_positives_do_not_match(title):
    assert _legal(title) == []


@pytest.mark.parametrize("title, want", [
    # Known, accepted matches that are not a claim against the company:
    # recorded term by term, so a readout can separate them.
    ("William Blair reiterates AST SpaceMobile stock rating after engine investigation By Investing.com - Investing.com",
     ["investigation"]),                                                                        # (row)
    ("Visa identified more than $1.4 billion in potential fraud. Scam activity rose 40% in six months. - Stock Titan",
     ["fraud"]),                                                                                # (row)
    ("Trump’s Justice Department Sues Arkansas to Protect Kalshi. That’s Good News for Robinhood", ["sues"]),  # (row)
])
def test_accepted_non_claim_matches(title, want):
    assert _legal(title) == want


def test_legal_terms_never_make_a_deal_item():
    title = "Zscaler sued over alleged accounting fraud; class action filed"
    terms = me.material_event_terms(title)
    assert "sued" in terms
    assert "class action" in terms
    assert me.deal_item("ZS", "Zscaler", title, "8-K", terms, True) is None


def test_mixed_groups_are_listed():
    rec = me.material_event_record("Acme CFO resigns amid fraud investigation")
    assert rec["material_event_groups"] == ["legal", "management"]
    assert rec["material_event_terms"] == ["resigns", "fraud", "investigation"]


def test_no_alleged_terms():
    names = {t[0] for t in me.TERMS}
    assert not names & {"alleged", "allegation", "allegations"}


def test_the_registry_card_names_legal():
    import importlib.util
    import os
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "scripts", "shadow_registry_check.py")
    spec = importlib.util.spec_from_file_location("shadow_registry_legal", path)
    reg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reg)
    st = next(s for s in reg.STAGES if s["stage"] == "material_event_terms")
    assert "legal" in st["card"]


def test_template_shas_unchanged():
    assert analyst._template_shas() == {
        "prompt_template_sha": "6b93fe2037b7", "brief_template_sha": "2d7efec589d0",
        "prompt_template_full_sha": "c553694b23b4", "brief_template_full_sha": "a994de527dcd",
        "prompt_db_queries_sha": "1ce9c6ccff32", "addon_template_sha": "ea7b89255103"}
