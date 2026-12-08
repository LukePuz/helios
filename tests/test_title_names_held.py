"""Screen provenance title_names_held (audit 2026-12-07 19:23 #2): other
held names a title names. Record only. No DB, no network."""
from unittest.mock import patch

import pytest

from agents import screener

WL = {"NVDA": {"company": "Nvidia"}, "AVGO": {"company": "Broadcom"},
      "META": {"company": "Meta Platforms"}, "IONQ": {"company": "IonQ"},
      "ANET": {"company": "Arista Networks"}}
HELD = [{"ticker": "NVDA"}, {"ticker": "IONQ"}, {"ticker": "ANET"}]


@pytest.fixture(autouse=True)
def _fresh_cache():
    screener._held_set_cache.update(at=0.0, tickers=None, failed_at=None)
    yield
    screener._held_set_cache.update(at=0.0, tickers=None, failed_at=None)


def _run(ticker, title, held=HELD):
    with patch("db.get_all_position_stops", return_value=held), \
         patch("knowledge_loader.load_watchlist", return_value=WL):
        return screener._title_names_held(ticker, title)


@pytest.mark.parametrize("ticker,title", [
    # Verbatim from celery_screen_worker.log 12-07 (cut at ~60 characters).
    ("AVGO", "Nvidia Falls After Delayed 10-Q"),
    ("MU", "Update: US Equity Indexes Slide as Nvidia's Unravelling Hits"),
    ("META", "Nvidia, Tesla Drag the Nasdaq Down 360 Points"),
])
def test_a_held_names_story_under_a_peer_is_recorded(ticker, title):
    assert _run(ticker, title) == ["NVDA"]


def test_the_rows_own_ticker_is_left_out_and_order_is_sorted():
    assert _run("NVDA", "Nvidia Falls After Delayed 10-Q") == []
    assert _run("AVGO", "IonQ and Nvidia rally; Arista Networks flat") == ["ANET", "IONQ", "NVDA"]


def test_a_title_naming_no_held_company_is_empty():
    assert _run("AVGO", "Broadcom beats on AI revenue") == []
    assert _run("AVGO", "") == []
    screener._held_set_cache.update(at=0.0, tickers=None, failed_at=None)   # past the 60 s cache
    assert _run("AVGO", "Nvidia Falls", held=[]) == []


def test_the_read_is_strict_and_a_failure_is_none_not_an_empty_book():
    """Review of 850b2e45: the non-strict read returned [] on a query error."""
    calls = []

    def read(strict=False):
        calls.append(strict)
        raise RuntimeError("db")

    with patch("db.get_all_position_stops", side_effect=read):
        assert screener._title_names_held("AVGO", "Nvidia Falls") is None
    assert calls == [True]
    screener._held_set_cache.update(at=0.0, tickers=None, failed_at=None)
    with patch("db.get_all_position_stops", return_value=HELD), \
         patch("knowledge_loader.load_watchlist", side_effect=RuntimeError("wl")):
        assert screener._title_names_held("AVGO", "Nvidia Falls") is None


def test_a_failure_is_remembered_for_15_s_then_retried():
    with patch("db.get_all_position_stops", side_effect=RuntimeError("db")) as rd, \
         patch("time.monotonic", return_value=1000.0):
        assert screener._held_set() is None
        assert screener._held_set() is None
    assert rd.call_count == 1
    with patch("db.get_all_position_stops", return_value=HELD) as rd2, \
         patch("time.monotonic", return_value=1016.0):
        assert screener._held_set() == {"NVDA", "IONQ", "ANET"}
    assert rd2.call_count == 1


def test_a_held_ticker_off_the_watchlist_matches_on_the_ticker():
    held = HELD + [{"ticker": "SMCI"}]
    assert _run("AVGO", "SMCI shares slide; $SMCI delays filing", held=held) == ["SMCI"]


def test_the_held_set_is_read_once_a_minute():
    with patch("db.get_all_position_stops", return_value=HELD) as rd, \
         patch("knowledge_loader.load_watchlist", return_value=WL), \
         patch("time.monotonic", side_effect=[1000.0, 1030.0, 1061.0] + [1061.0] * 10):
        screener._title_names_held("AVGO", "Nvidia Falls")
        screener._title_names_held("AVGO", "Nvidia Falls")
        screener._title_names_held("AVGO", "Nvidia Falls")
    assert rd.call_count == 2
