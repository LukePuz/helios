"""The "management" group in agents/material_event.TERMS (roadmap 04f8):
words for an executive change in a screened item's title (bare role words
are left out), recorded on the
SCREENED_OUT provenance like the other groups. Record only: the deal record
reads the deal group alone, and the screener's and analyst's templates are
unchanged. Titles marked (row) are verbatim from screened rows, 11-09..11-25."""
import pytest

from agents import analyst, material_event as me

IONQ = "IonQ Stock Slips as Quantum Firm Reshuffles Finance Team and Courts Washington - ad-hoc-news.de"


def _mgmt(title):
    return [n for n in me.material_event_terms(title)
            if dict((t[0], t[1]) for t in me.TERMS)[n] == "management"]


def test_the_held_ionq_title_matches_reshuffle():          # (row) screened out 11-25 16:09
    assert me.material_event_terms(IONQ) == ["reshuffle"]
    rec = me.material_event_record(IONQ)
    assert rec["material_event_groups"] == ["management"]
    assert rec["material_event_terms"] == ["reshuffle"]


# Terms come back in TERMS order, not title order.
@pytest.mark.parametrize("title, want", [
    ("IonQ Stock Falls 6.4% as CFO Inder Singh Steps Down (Nov 13) - Gotrade", ["steps down"]),  # (row)
    ("Nvidia CEO Jensen Huang resigns as $700 billion crisis deepens", ["resigns"]),            # (row)
    ("What to make of Jensen Huang's resignation: AI Investing Panel", ["resignation"]),               # (row)
    ("Meta Platforms Infrastructure Head Santosh Janardhan to Depart in Early 2027", ["departs"]),     # (row)
    ("Nvidia CEO Jensen Huang's departure creates some real risks, analyst says", ["departure"]),  # (row)
    ("Nvidia re-appoints Jensen Huang as CEO after affair scandal", ["appoints"]),             # (row)
    ("Could Nvidia’s leadership change fuel a new wave of chip rivals?", ["leadership change"]),       # (row)
    ("Acme Appoints Jane Doe Chief Financial Officer", ["appoints"]),
    ("Acme names Jane Doe as chief executive officer", ["names as"]),
    ("Acme Names Jane Doe As New CFO", ["names as"]),
    ("Acme named John Smith as its interim president", ["names as"]),
    ("Acme's chief operating officer stepped down", ["steps down"]),
    ("Acme CFO appointed to the board", ["appointed"]),
    ("Acme announces a finance re-shuffle", ["reshuffle"]),
])
def test_management_terms(title, want):
    assert _mgmt(title) == want


@pytest.mark.parametrize("title", [
    "Top AI names to watch as earnings season nears",
    "5 Tech Names To Watch As Rates Fall",
    "Brand names as a moat: why Apple keeps pricing power",
    "Big names as cheap as they have been in years",
    "Acme renames its cloud unit",
    "Acme stock disappointing after results",
    "Investors disappointed by guidance",
    "Acme steps up buybacks",
    "Cooler demand lifts Vertiv",
    "Coors Light sales slip",
    "Acme chief scientist joins rival",
    "Acme leadership in AI chips",
    "Shuffle of index weights lifts the stock",
    # Bare role words no longer match (558 of the 638 titles the wider list
    # matched had a bare CEO, mostly a mention).
    "Oracle CFO: Cloud Demand Strong As Company Touts Growth Targets",                 # (row)
    "CFOs On the Move: Week ending Nov. 13",                                            # (row)
    "CoreWeave (CRWV) COO Jain sold shares",
    "Nvidia chief executive officer speaks at the conference",
])
def test_management_false_positives_do_not_match(title):
    assert _mgmt(title) == []


@pytest.mark.parametrize("title, want", [
    # Known, accepted matches that are not management changes: a political "resign", a "departs the watchlist", a
    # picks-list "reshuffles". Recorded term by term, so a readout can
    # separate them.
    ("Scaramucci Says Rubio and Bessent ‘Should Resign’: What Do Prediction Markets Say?", ["resigns"]),  # (row)
    ("Best Stocks For The Long Term: Will These Tech Stocks Depart The Watchlist?", ["departs"]),      # (row)
    ("Evercore ISI reshuffles Top Picks After Q3 Results, Swaps No. 3 Large-Cap Long", ["reshuffle"]),  # (row)
])
def test_accepted_non_change_matches(title, want):
    assert _mgmt(title) == want


def test_management_terms_never_make_a_deal_item():
    title = "Zscaler CEO steps down; Zscaler names Jane Doe as CEO"
    terms = me.material_event_terms(title)
    assert "steps down" in terms and "names as" in terms
    assert me.deal_item("ZS", "Zscaler", title, "8-K", terms, True) is None


def test_mixed_groups_are_listed():
    rec = me.material_event_record("Acme to acquire Beta; Beta CEO resigns")
    assert rec["material_event_groups"] == ["deal", "management"]
    assert rec["material_event_terms"] == ["acquire", "resigns"]


def test_existing_groups_unchanged():
    groups = [g for _, g, _ in me.TERMS]
    assert groups[:9] == ["deal"] * 7 + ["offering", "guidance"]
    assert set(groups[9:19]) == {"management"}
    assert set(groups[19:30]) == {"legal"}
    assert set(groups[30:35]) == {"credit_rating"}
    assert groups[35:] == ["guidance", "late_filing"]  # guidance change (04gn), late filing (04hb)
    assert len(groups) == 37


def test_no_bare_role_terms():
    names = {t[0] for t in me.TERMS}
    assert not names & {"CFO", "CEO", "COO", "chief financial officer",
                        "chief executive officer", "chief operating officer"}


def test_the_registry_card_names_management():
    import importlib.util
    import os
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "scripts", "shadow_registry_check.py")
    spec = importlib.util.spec_from_file_location("shadow_registry_mgmt", path)
    reg = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(reg)
    st = next(s for s in reg.STAGES if s["stage"] == "material_event_terms")
    assert "management" in st["card"]


def test_template_shas_unchanged():
    assert analyst._template_shas() == {
        "prompt_template_sha": "20741dbf0d97", "brief_template_sha": "2d7efec589d0",
        "prompt_template_full_sha": "9ff2d21497b2", "brief_template_full_sha": "a994de527dcd",
        "prompt_db_queries_sha": "1ce9c6ccff32", "addon_template_sha": "ea7b89255103"}
