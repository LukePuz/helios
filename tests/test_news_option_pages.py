"""Option-contract quote pages (audit 2026-12-01 12:53 #1): counted on every
poll; skipped only when config.NEWS_OPTION_PAGE_FILTER_ENABLED is on."""
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import MagicMock, patch

import config
from ingestion import news

OPT = "ANET Dec 2026 125.000 call (ANET261204C00125000) Stock Price, News, Quote"
REAL = "Arista Networks wins a cloud order"


def _rss(titles):
    pub = format_datetime(datetime.now(timezone.utc) - timedelta(hours=1))
    items = "".join(f"<item><title>{t}</title><link>https://x/{i}</link><pubDate>{pub}</pubDate></item>"
                    for i, t in enumerate(titles))
    return MagicMock(content=f"<rss><channel>{items}</channel></rss>".encode(),
                     raise_for_status=lambda: None)


def _google(titles, on):
    news._OPTION_PAGES.clear()
    with patch.object(config, "NEWS_OPTION_PAGE_FILTER_ENABLED", on), \
         patch("ingestion.news.requests.get", return_value=_rss(titles)), \
         patch("ingestion.news._is_seen", return_value=False), \
         patch("ingestion.news._is_seen_title", return_value=False):
        return news._google_news_rss("ANET", "Arista Networks")


def test_is_option_page():
    assert news.is_option_page(OPT)
    assert news.is_option_page("AAOI Nov 2026 41.000 put (AAOI261127P00041000)")
    assert not news.is_option_page(REAL)
    assert not news.is_option_page("NVDA stock up 3% on 20261201 order")
    assert not news.is_option_page(None)


def test_shipped_default_is_off():
    assert config.NEWS_OPTION_PAGE_FILTER_ENABLED is False


def test_off_counts_but_keeps_every_item():
    out = _google([OPT, REAL], on=False)
    assert [i["title"] for i in out] == [OPT, REAL]
    assert news._OPTION_PAGES == {"google_news:ANET": 1}


def test_on_skips_option_pages_only():
    out = _google([OPT, REAL], on=True)
    assert [i["title"] for i in out] == [REAL]
    assert news._OPTION_PAGES == {"google_news:ANET": 1}


def test_yfinance_option_page_skipped_when_on():
    raw = [{"content": {"uuid": "u1", "title": OPT, "pubDate": datetime.now(timezone.utc).isoformat()}},
           {"content": {"uuid": "u2", "title": REAL, "pubDate": datetime.now(timezone.utc).isoformat()}}]
    news._OPTION_PAGES.clear()
    with patch.object(config, "NEWS_OPTION_PAGE_FILTER_ENABLED", True), \
         patch("ingestion.news.yf.Ticker", return_value=MagicMock(news=raw)), \
         patch("ingestion.news._is_seen", return_value=False), \
         patch("ingestion.news._is_seen_title", return_value=False):
        out = news._yfinance_news("ANET")
    assert [i["title"] for i in out] == [REAL]
    assert news._OPTION_PAGES == {"yfinance:ANET": 1}


def test_poll_logs_the_count(caplog):
    def g(ticker, company=""):
        news._OPTION_PAGES["google_news:" + ticker] = 2
        return []
    with patch.object(config, "NEWS_OPTION_PAGE_FILTER_ENABLED", False), \
         patch("knowledge_loader.get_all_tickers", return_value=["ANET"]), \
         patch("knowledge_loader.load_watchlist", return_value={}), \
         patch("ingestion.news._yfinance_news", return_value=[]), \
         patch("ingestion.news._google_news_rss", side_effect=g), \
         patch("ingestion.news.time.sleep"), caplog.at_level("INFO"):
        news.poll_once()
    assert "News option-contract pages seen (filter off, would drop): 2" in caplog.text


def _rss_ages(ages_h):
    items = "".join(
        f"<item><title>Arista item {i}</title><link>https://y/{i}</link>"
        f"<pubDate>{format_datetime(datetime.now(timezone.utc) - timedelta(hours=h))}</pubDate></item>"
        for i, h in enumerate(ages_h))
    return MagicMock(content=f"<rss><channel>{items}</channel></rss>".encode(),
                     raise_for_status=lambda: None)


def test_past_cap_in_window_counts_only_items_after_the_cap():
    news._PAST_CAP_IN_WINDOW.clear()
    ages = [1] * news._FEED_CAP + [2, 3, 100, 200, 5]     # past the cap: 3 in window, 2 aged
    with patch("ingestion.news.requests.get", return_value=_rss_ages(ages)), \
         patch("ingestion.news._is_seen", return_value=False) as seen, \
         patch("ingestion.news._is_seen_title", return_value=False):
        out = news._google_news_rss("ANET", "Arista Networks")
    assert len(out) == news._FEED_CAP
    assert news._PAST_CAP_IN_WINDOW == {"ANET": 3}
    assert seen.call_count == news._FEED_CAP          # no seen read past the cap


def test_short_feed_has_no_past_cap_count():
    news._PAST_CAP_IN_WINDOW.clear()
    with patch("ingestion.news.requests.get", return_value=_rss_ages([1, 2])), \
         patch("ingestion.news._is_seen", return_value=False), \
         patch("ingestion.news._is_seen_title", return_value=False):
        news._google_news_rss("ANET", "Arista Networks")
    assert news._PAST_CAP_IN_WINDOW == {}


def test_poll_logs_the_past_cap_count(caplog):
    def g(ticker, company=""):
        news._PAST_CAP_IN_WINDOW[ticker] = 4
        return []
    with patch("knowledge_loader.get_all_tickers", return_value=["ANET"]), \
         patch("knowledge_loader.load_watchlist", return_value={}), \
         patch("ingestion.news._yfinance_news", return_value=[]), \
         patch("ingestion.news._google_news_rss", side_effect=g), \
         patch("ingestion.news.time.sleep"), caplog.at_level("INFO"):
        news.poll_once()
    assert "past the cap (8) with a pubDate in the age window" in caplog.text
    assert ": 4 across 1 ticker(s)" in caplog.text
