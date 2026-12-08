"""Record-only dated-event key (agents/dated_event.py; option W1 of the held
dated-events design). Titles are the ones screened on 12-07 (from
celery_screen_worker.log) plus synthetic edge cases. No I/O."""
from datetime import date, datetime
from unittest.mock import patch

from agents.dated_event import dated_event_record

MON = date(2026, 12, 7)   # a Monday


def test_weekday_title_reads_as_the_coming_wednesday():
    r = dated_event_record("MU Stock: Fed, Broadcom, Nvidia 10-Q All on Wednesday", MON)
    assert r["dates"] == [{"text": "Wednesday", "date": "2026-12-09", "precision": "weekday",
                           "days_ahead": 2, "is_future": True, "is_today": False}]
    assert r["any_future"] is True and r["event_terms"] == ["10-q", "fed"]


def test_month_day_ahead():
    r = dated_event_record("Prediction: Dec. 17 Will Be a Crucial Moment for Nvidia Stock", MON)
    assert r["dates"][0]["date"] == "2026-12-17" and r["dates"][0]["days_ahead"] == 10


def test_past_month_day_is_not_future():
    r = dated_event_record("Nvidia shares fell Nov. 25 after the report", MON)
    assert r["dates"][0]["is_future"] is False and r["dates"][0]["days_ahead"] == -12
    assert r["any_future"] is False and r["event_terms"] == ["report"]


def test_january_in_december_is_next_year():
    r = dated_event_record("Investor day set for January 14", MON)
    assert r["dates"][0]["date"] == "2027-01-14" and r["event_terms"] == ["investor day"]


def test_numeric_and_relative_dates():
    r = dated_event_record("Vote on 12/18; hearing tomorrow", MON)
    assert [d["date"] for d in r["dates"]] == ["2026-12-18", "2026-12-08"]
    assert set(r["event_terms"]) == {"vote", "hearing"}


def test_titles_without_dates_are_none():
    for t in ["Nvidia Is Expected to Miss Its 10-Q Deadline", "24/7 trading comes to Nasdaq",
              "Shares rose 3% on $1/2 dividend", "", None, 12]:
        assert dated_event_record(t, MON) is None, t


def test_may_needs_a_day():
    assert dated_event_record("Stock may 5x says analyst", MON) is None
    assert dated_event_record("The stock may rise", MON) is None
    assert dated_event_record("Annual meeting May 5", MON)["dates"][0]["date"] == "2027-05-05"


def test_at_most_three_dates_and_no_title_text():
    r = dated_event_record("Dec 9, Dec 10, Dec 11 and Dec 12 events", MON)
    assert len(r["dates"]) == 3
    assert set(r) == {"dates", "any_future", "event_terms", "version"}


def test_monday_recap_of_friday_is_past():
    r = dated_event_record("Arm Stock Tumbles 10.15% on Friday, Down 5.9% in Five Sessions", MON)
    assert r["dates"][0]["date"] == "2026-12-04" and r["any_future"] is False


def test_today_is_neither_past_nor_future():
    r = dated_event_record("Why Is NVIDIA Stock Sinking Monday?", MON)
    d = r["dates"][0]
    assert d["is_today"] is True and d["is_future"] is False and r["any_future"] is False


def test_thursday_on_a_monday_reads_ahead():
    assert dated_event_record("Earnings Thursday", MON)["dates"][0]["days_ahead"] == 3


def test_datetime_now_and_default_clock():
    r = dated_event_record("Earnings on Thursday", datetime(2026, 12, 7, 9, 0))
    assert r["dates"][0]["date"] == "2026-12-10"
    assert dated_event_record("Earnings on Thursday") is not None


def test_never_raises():
    with patch("agents.dated_event._mentions", side_effect=RuntimeError("x")):
        assert dated_event_record("Dec 9", MON) == {"error": "RuntimeError"}


def test_screen_provenance_carries_the_key():
    import agents.screener as screener
    with patch("agents.screener._call_ollama", return_value=None), \
         patch("agents.screener._note_keyword_fallback"), patch("feed.emit"), \
         patch("db.get_position_stop", return_value=None):
        p = screener.screen({"ticker": "NVDA", "source": "news",
                             "title": "Nvidia 10-Q All on Wednesday"})["provenance"]
    assert p["dated_event"]["dates"][0]["precision"] == "weekday"
