"""Google News 429 retry (limitations audit 2026-12-03 13:23 #2, roadmap
04gq): every poll logs the tickers whose Google feed answered HTTP 429; with
config.NEWS_429_RETRY_ENABLED on they are fetched once more after the loop
and their items join the poll through the same batch dedupe."""
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import MagicMock, patch

import requests

import config
from ingestion import news


def _ok(title):
    pub = format_datetime(datetime.now(timezone.utc) - timedelta(hours=1))
    body = (f"<rss><channel><item><title>{title}</title><link>https://x/{abs(hash(title))}</link>"
            f"<pubDate>{pub}</pubDate></item></channel></rss>")
    return MagicMock(content=body.encode(), raise_for_status=lambda: None)


def _429():
    resp = MagicMock(status_code=429)
    err = requests.HTTPError("429 Client Error: Too Many Requests", response=resp)

    def boom():
        raise err
    return MagicMock(raise_for_status=boom)


def _poll(responses, on, caplog):
    """responses: the Google responses in call order (yfinance returns [])."""
    with patch.object(config, "NEWS_429_RETRY_ENABLED", on), \
         patch.object(config, "NEWS_429_RETRY_WAIT_S", 0), \
         patch.object(config, "NEWS_429_RETRY_GAP_S", 0), \
         patch("knowledge_loader.get_all_tickers", return_value=["ANET", "IONQ"]), \
         patch("knowledge_loader.load_watchlist",
               return_value={"ANET": {"company": "Arista Networks"}, "IONQ": {"company": "IonQ"}}), \
         patch("ingestion.news._yfinance_news", side_effect=lambda t: []), \
         patch("ingestion.news.requests.get", side_effect=responses) as get, \
         patch("ingestion.news._is_seen", return_value=False), \
         patch("ingestion.news._is_seen_title", return_value=False), \
         patch("ingestion.news.time.sleep"), caplog.at_level("INFO"):
        out = news.poll_once()
    return out, get


def test_shipped_default_is_off():
    assert config.NEWS_429_RETRY_ENABLED is False


def test_is_429():
    assert news._is_429(requests.HTTPError(response=MagicMock(status_code=429)))
    assert not news._is_429(requests.HTTPError(response=MagicMock(status_code=503)))
    assert not news._is_429(TimeoutError("read timed out"))


def test_off_logs_would_retry_and_fetches_nothing_more(caplog):
    out, get = _poll([_ok("Arista Networks wins a cloud order"), _429()], False, caplog)
    assert get.call_count == 2
    assert [i["ticker"] for i in out] == ["ANET"]
    assert "News Google 429 this poll: 1 ticker(s), would retry" in caplog.text
    assert "['IONQ']" in caplog.text


def test_on_retries_once_and_adds_the_items(caplog):
    out, get = _poll([_ok("Arista Networks wins a cloud order"), _429(),
                      _ok("IonQ signs a quantum networking deal")], True, caplog)
    assert get.call_count == 3
    assert sorted(i["ticker"] for i in out) == ["ANET", "IONQ"]
    assert "1 ticker(s) retried once, 1 recovered (1 new item(s)), 0 still 429: []" in caplog.text


def test_on_a_second_429_is_reported_and_not_retried_again(caplog):
    out, get = _poll([_429(), _429(), _429(), _429()], True, caplog)
    assert get.call_count == 4
    assert out == []
    assert "2 ticker(s) retried once, 0 recovered (0 new item(s)), 2 still 429: ['ANET', 'IONQ']" \
        in caplog.text


def test_no_429_no_line(caplog):
    _poll([_ok("Arista Networks wins a cloud order"), _ok("IonQ signs a deal")], True, caplog)
    assert "429" not in caplog.text


def test_retry_dedupes_against_the_poll():
    keys, items = {("IONQ", news._title_key("IonQ signs a deal"))}, []
    news._RATE_LIMITED[:] = ["IONQ"]
    with patch.object(config, "NEWS_429_RETRY_ENABLED", True), \
         patch.object(config, "NEWS_429_RETRY_WAIT_S", 0), \
         patch.object(config, "NEWS_429_RETRY_GAP_S", 0), \
         patch("ingestion.news._google_news_rss",
               return_value=[{"ticker": "IONQ", "title": "IonQ signs a deal"}]), \
         patch("ingestion.news.time.sleep"):
        news._retry_rate_limited({}, keys, items)
    assert items == []


def test_retry_fetches_are_booked_apart_and_take_no_part_in_outage(caplog):
    with patch("ingestion.news._track_feed_outage") as outage:
        out, get = _poll([_429(), _429(), _429(), _429()], True, caplog)
    st = news._FEED_STATS
    assert st["google_news"]["tickers"] == 2 and st["google_news"]["failed"] == 2
    assert st["google_news_retry"]["tickers"] == 2 and st["google_news_retry"]["failed"] == 2
    assert [c.args[0] for c in outage.call_args_list] == ["google_news"]
    assert "News feed google_news_retry failed for all" not in caplog.text
    assert "google_news_retry tickers 2" in caplog.text
    assert news._RETRY_PASS is False


def test_off_books_nothing_under_retry(caplog):
    _poll([_ok("Arista Networks wins a cloud order"), _429()], False, caplog)
    assert "google_news_retry" not in news._FEED_STATS
    assert news._FEED_STATS["google_news"]["tickers"] == 2
