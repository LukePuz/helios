"""Late-filing term (audit 2026-12-04 11:23 #1, roadmap 04hb): record only.
Verbatim screen-log titles from 12-04 (cut at 60 characters)."""
import pytest

from agents import material_event as me


@pytest.mark.parametrize("title", [
    "Nvidia Reportedly Delays 10-Q Filing After Huang's Congressi",
    "Nvidia likely to delay its quarterly financial report, Semaf",
    "Nvidia Stock Plummets on Report It Is Delaying Its 10-Q - Ba",
    "Nvidia's 10-Q Is Delayed. Here's What I'm Looking for When I",
    "NT 10-Q",
    "Form 12b-25 filed",
])
def test_late_filing_titles(title):
    assert me.material_event_terms(title) == ["late filing"], title


@pytest.mark.parametrize("title", [
    "Intel Stock Gets Snagged in Report of Delay at Elon Musk’s C",
    "Nasdaq set for lower open as Nvidia falls on report of delay",
    "Nvidia files its 10-Q",
])
def test_other_delays_do_not_match(title):
    assert "late filing" not in me.material_event_terms(title), title


def test_the_group_is_last():
    assert me.TERMS[-1][:2] == ("late filing", "late_filing")
