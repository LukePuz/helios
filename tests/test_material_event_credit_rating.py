"""The "credit_rating" group in agents/material_event.TERMS (audit
2026-11-26-0853 #5): a rating agency's CreditWatch, rating cut or downgrade,
credit warning, "credit negative" call, or outlook moved to negative, in a
screened item's title, recorded on the SCREENED_OUT provenance like the other
groups. Record only: the deal record reads the deal group alone, and the
screener's and analyst's templates are unchanged. Titles marked (row) are
verbatim from screened rows, 11-09..11-26."""
import pytest

from agents import analyst, material_event as me

# The two 11-26 NVDA S&P items (signals 105483 and 105511, both screened in).
SP_CUT = ("Nvidia Makes A Record $115.8 Billion In Revenue. Now S&P Warns Its Credit Rating "
          "Could Be Cut In 90 Days.")
SP_WARNING = "Does S&P's Credit Warning Matter For Nvidia Stock?"


def _credit(title):
    groups = {t[0]: t[1] for t in me.TERMS}
    return [n for n in me.material_event_terms(title) if groups[n] == "credit_rating"]


@pytest.mark.parametrize("title, want", [
    (SP_CUT, ["rating cut"]),             # (row) 105483, 11-26 07:10
    (SP_WARNING, ["credit warning"]),     # (row) 105511, 11-26 07:24
])
def test_the_11_26_nvda_sp_titles_match(title, want):
    assert _credit(title) == want
    rec = me.material_event_record(title)
    assert rec["material_event_groups"] == ["credit_rating"]
    assert rec["material_event_terms_sha"] == me.TERMS_SHA


@pytest.mark.parametrize("title, want", [
    ("Moody’s Lowers Nvidia’s Ratings Outlook to Stable From Positive", ["rating cut"]),  # (row)
    ("NVDA Stock Alert: What to Know as Moody's Cuts Nvidia's Outlook Rating - Barchart.com",
     ["rating cut"]),                                                                        # (row)
    ("Salesforce Sinks as S&P Cuts Its Rating to A on Deals and a Buyback",
     ["rating cut"]),                                                  # (row, the amount left out)
    ("Moody’s Says Jensen Huang’s Exit Is “Credit Negative” for Nvidia",
     ["credit negative"]),                                                                   # (row)
    ("S&P places Acme on CreditWatch with negative implications", ["creditwatch"]),
    ("Acme placed on Credit Watch by Fitch", ["creditwatch"]),
    ("Fitch downgrades Acme's credit rating to BB+", ["rating cut"]),
    ("Standard & Poor's lowers Acme ratings", ["rating cut"]),
    ("Fitch revises Acme outlook to negative", ["outlook to negative"]),
    ("S&P cuts outlook on Acme Corp to negative", ["outlook to negative"]),
    ("Moody's calls the deal credit-negative for Acme", ["credit negative"]),
    ("Moody's cuts Acme rating, places it on CreditWatch", ["creditwatch", "rating cut"]),
])
def test_credit_rating_terms(title, want):
    assert _credit(title) == want


@pytest.mark.parametrize("title", [
    # credit words that are not a rating action
    "AI Bots Are Using Credit Cards. Banks Are Racing to Keep Up.",                      # (row)
    "US credit card debt hits record in third quarter",              # (row, the amount left out)
    "Credit card rates cut as banks compete",
    "Tax credit cut hits EV makers",
    "Acme wins a tax credit for its new plant",
    "Acme credit facility renewed",
    # a raised rating
    "Snap Sinks 11% in a Week. S&P Just Raised Its Credit Rating",
    # the index, not the agency
    "US Stock Futures Edge Lower as Nvidia Leadership Changes Offset Cisco and Applied "
    "Materials Forecasts: Dow Jones, S&P, Nasdaq, Wall Street",                         # (row)
    "S&P 500 falls as analysts cut ratings on chip stocks",
    "Analysts cut ratings as the S&P 400 slides",
    # the retailer, not the agency
    "Abercrombie & Fitch Co. Q3 2026 Earnings Call Summary",                             # (row)
    "Abercrombie & Fitch lowers its ratings outlook",
    "Abercrombie and Fitch cuts rating guidance",
    # S&P Global's own guidance (no "rating" word)
    "S&P Global lowers its 2027 outlook",
    # an agency name with no rating action
    "Moody's Analytics hires a new economist",
    "Fitch Ratings opens an office in Austin",
    # "outlook" without "to negative"
    "Acme lowers its outlook",
    "Outlook to remain negative-free",
])
def test_credit_rating_false_positives_do_not_match(title):
    assert _credit(title) == []


def test_credit_rating_terms_never_make_a_deal_item():
    title = "Moody's cuts Acme rating after the acquisition"
    terms = me.material_event_terms(title)
    assert "rating cut" in terms and "acquire" in terms
    rec = me.material_event_record(title)
    assert rec["material_event_groups"] == ["credit_rating", "deal"]   # sorted
    assert me.deal_item("ACME", "Acme", "S&P cuts Acme rating", "8-K",
                        me.material_event_terms("S&P cuts Acme rating"), True) is None


def test_the_group_is_last_and_has_five_terms():
    groups = [g for _, g, _ in me.TERMS]
    assert groups[30:35] == ["credit_rating"] * 5
    assert [t[0] for t in me.TERMS[30:35]] == ["creditwatch", "rating cut", "credit warning",
                                               "credit negative", "outlook to negative"]


def test_the_terms_sha_moved():
    assert me.TERMS_SHA == "ae8d3cd99fdb"         # with the late-filing term (04hb)
    assert me.TERMS_SHA not in ("5fcc5c78ade3",   # with the guidance-change term (live 12-04)
                                "8d0296c7116f",   # with the credit_rating group (live 12-03)
                                "37c3095f34f4",   # with the legal group (04b8f19)
                                "3e76f9eda926")   # live 11-26 (deploy-2026-11-26)


def test_the_registry_card_names_credit_rating():
    import importlib.util
    import os
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "scripts", "shadow_registry_check.py")
    spec = importlib.util.spec_from_file_location("shadow_registry_credit", path)
    reg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reg)
    st = next(s for s in reg.STAGES if s["stage"] == "material_event_terms")
    assert "credit-rating" in st["card"]


def test_template_shas_unchanged():
    assert analyst._template_shas() == {
        "prompt_template_sha": "20741dbf0d97", "brief_template_sha": "2d7efec589d0",
        "prompt_template_full_sha": "9ff2d21497b2", "brief_template_full_sha": "a994de527dcd",
        "prompt_db_queries_sha": "1ce9c6ccff32", "addon_template_sha": "ea7b89255103"}
