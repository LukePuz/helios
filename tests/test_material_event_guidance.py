"""The "guidance change" term in agents/material_event.TERMS (audit
2026-12-03 07:23 #3, roadmap 04gn): a company's guidance, outlook or
forecast raised, cut, lowered, reaffirmed and so on, recorded like the other
groups. Analyst estimate changes and ratings outlooks are left out. Record
only: the deal record reads the deal group alone, and the screener's and
analyst's templates are unchanged. Titles marked (row) are from the screen
logs to 2026-12-03 (cut at ~60 characters there)."""
import pytest

from agents import analyst, material_event as me


def _guidance(title):
    groups = {t[0]: t[1] for t in me.TERMS}
    return [n for n in me.material_event_terms(title) if groups[n] == "guidance"]


@pytest.mark.parametrize("title", [
    "Salesforce raises full-year revenue outlook after strong Q3",   # (row)
    "CoreWeave beats on revenue and lifts guidance, easing AI slo",  # (row)
    "Nebius Lowers Outlook, Addresses Worries Over Financing AI B",  # (row)
    "Nebius Group (NBIS) Cuts 2026 Outlook So Is The Selloff A Bu",  # (row)
    "Arista Networks Reaffirms $18.5 Billion Outlook as AI Fabric",  # (row)
    "Palo Alto Networks Raises Its Annual Revenue Forecast as PAN",  # (row)
    "Dell handily tops estimates, lifts sales and profit guidance",  # (row)
])
def test_company_guidance_changes_match(title):
    assert _guidance(title) == ["guidance change"]
    assert me.material_event_record(title)["material_event_groups"] == ["guidance"]


@pytest.mark.parametrize("title", [
    "These Analysts Slash Their Forecasts On MongoDB After Q3 Res",  # (row) estimates
    "Credo Technology Analysts Lower Their Forecasts Following Q2",  # (row) estimates
    "Microsoft Stocks Edge Lower as Outlook and Teams Outage Tops",  # (row) bare lower
    "AMD's CFO Expects Revenue to Grow 'More Than 80%' in 2027",     # (row) no change verb
    "Acme guidance unchanged",
])
def test_non_changes_do_not_match(title):
    assert _guidance(title) == []


def test_ratings_outlook_stays_credit_rating():
    title = "Moody\u2019s Lowers Nvidia\u2019s Ratings Outlook to Stable From Positive"  # (row)
    assert _guidance(title) == []
    assert me.material_event_terms(title) == ["rating cut"]


def test_withdraws_guidance_still_matches_alone():
    assert _guidance("Acme withdraws its full-year guidance") == ["withdraws guidance"]


def test_the_term_is_present_and_record_only():
    # Last when added (batch-1203); the late-filing term (batch-1204) now follows it.
    assert ("guidance change", "guidance") in [t[:2] for t in me.TERMS]
    assert "material_event" not in " ".join(analyst._BRIEF_MODULES)
