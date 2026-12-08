"""poll_news soft time limit (audit 2026-12-07 11:23 #4): a stuck pass ends
before the next one is due and is not retried. No network, no DB."""
from unittest.mock import patch

import pytest
from celery.exceptions import SoftTimeLimitExceeded

import tasks


def test_limit_ends_a_pass_before_the_next_is_due():
    t = tasks.poll_news
    sched = tasks.app.conf.beat_schedule["poll-news"]["schedule"]
    assert t.soft_time_limit == tasks._POLL_NEWS_SOFT_LIMIT_S < sched
    assert t.time_limit > t.soft_time_limit
    # Today's passes took 447-493 s; the limit leaves room for a slow one.
    assert tasks._POLL_NEWS_SOFT_LIMIT_S >= 600


def test_a_stopped_pass_is_not_retried_and_marks_the_heartbeat():
    with patch("ingestion.news.poll_once", side_effect=SoftTimeLimitExceeded()), \
         patch("knowledge_loader.load_watchlist", return_value={}), \
         patch("tasks._heartbeat_fail") as fail, \
         patch.object(tasks.poll_news, "retry") as retry:
        tasks.poll_news.run()
    retry.assert_not_called()
    assert "soft time limit" in fail.call_args[0][1]


def test_other_errors_still_retry():
    with patch("ingestion.news.poll_once", side_effect=RuntimeError("feed")), \
         patch("knowledge_loader.load_watchlist", return_value={}), \
         patch("tasks._heartbeat_fail"), \
         patch.object(tasks.poll_news, "retry", side_effect=RuntimeError("retry")) as retry:
        with pytest.raises(RuntimeError, match="retry"):
            tasks.poll_news.run()
    retry.assert_called_once()


# The fetch deadline and the soft-limit re-raise (audit 2026-12-07 13:23 #1).
def test_poll_once_stops_fetching_at_the_deadline_and_returns_what_it_has():
    from ingestion import news
    clock = [0.0]

    def fetch(src, ticker, fn, *a):
        clock[0] += 100.0
        return [{"title": f"{ticker} {src}", "ticker": ticker, "url": f"u/{ticker}/{src}"}]

    with patch("knowledge_loader.get_all_tickers", return_value=["A", "B", "C", "D", "E"]), \
         patch("knowledge_loader.load_watchlist", return_value={}), \
         patch.object(news, "_feed_clock", side_effect=lambda: clock[0]), \
         patch.object(news, "_timed_fetch", side_effect=fetch), \
         patch.object(news, "_retry_rate_limited") as retry, \
         patch.object(news, "_pass_order", side_effect=lambda t: (list(t), 0)), \
         patch.object(news, "_log_feed_stats"), patch("time.sleep"):
        items = news.poll_once(deadline_s=350)
    # Each ticker costs 200 s: A (0-200), B (200-400); at 400 >= 350 the loop stops.
    assert sorted({i["ticker"] for i in items}) == ["A", "B"]
    assert news._POLL_TIMES["cut_skipped"] == 3
    assert news._POLL_TIMES["cut_tickers"] == ["C", "D", "E"]
    retry.assert_not_called()


def test_pass_order_rotates_a_quarter_each_period():
    """Audit 2026-12-07 15:23 #3: a cut pass skipped the same alphabetical tail."""
    from ingestion import news
    t = [f"T{i:02d}" for i in range(8)]
    starts = [news._pass_order(t, now_s=k * news._POLL_PERIOD_S + 5)[1] for k in range(5)]
    assert starts == [0, 2, 4, 6, 0]
    order, start = news._pass_order(t, now_s=news._POLL_PERIOD_S * 3)
    assert start == 6 and order == t[6:] + t[:6] and sorted(order) == t
    assert news._pass_order(["A"], now_s=1e9) == (["A"], 0)
    assert news._pass_order([], now_s=1e9) == ([], 0)
    assert news._pass_order(t, now_s="bad") == (t, 0)


def test_a_rotated_pass_cuts_a_different_tail():
    from ingestion import news
    clock = [0.0]

    def fetch(src, ticker, fn, *a):
        clock[0] += 100.0
        return []

    tickers = ["A", "B", "C", "D", "E", "F", "G", "H"]
    with patch("knowledge_loader.get_all_tickers", return_value=tickers), \
         patch("knowledge_loader.load_watchlist", return_value={}), \
         patch.object(news, "_feed_clock", side_effect=lambda: clock[0]), \
         patch.object(news, "_timed_fetch", side_effect=fetch), \
         patch.object(news, "_retry_rate_limited"), \
         patch("time.time", return_value=news._POLL_PERIOD_S * 1 + 1.0), \
         patch.object(news, "_log_feed_stats"), patch("time.sleep"):
        news.poll_once(deadline_s=350)
    assert news._POLL_TIMES["start_index"] == 2
    assert news._POLL_TIMES["cut_tickers"] == ["E", "F", "G", "H", "A", "B"]


def test_no_deadline_fetches_everything():
    from ingestion import news
    with patch("knowledge_loader.get_all_tickers", return_value=["A", "B"]), \
         patch("knowledge_loader.load_watchlist", return_value={}), \
         patch.object(news, "_timed_fetch", return_value=[]), \
         patch.object(news, "_retry_rate_limited") as retry, \
         patch.object(news, "_log_feed_stats"), patch("time.sleep"):
        news.poll_once()
    retry.assert_called_once()
    assert "cut_skipped" not in news._POLL_TIMES


def test_seen_checks_and_fetchers_let_the_soft_limit_through():
    from ingestion import news
    with patch("db.is_seen", side_effect=SoftTimeLimitExceeded()):
        with pytest.raises(SoftTimeLimitExceeded):
            news._is_seen("x")
        with pytest.raises(SoftTimeLimitExceeded):
            news._is_seen_title("x")
    with patch("db.is_seen", side_effect=RuntimeError("db")):
        assert news._is_seen("x") is False          # other errors still fail open
    with patch("requests.get", side_effect=SoftTimeLimitExceeded()):
        with pytest.raises(SoftTimeLimitExceeded):
            news._google_news_rss("NVDA", "Nvidia")
    with patch.object(news.yf, "Ticker", side_effect=SoftTimeLimitExceeded()):
        with pytest.raises(SoftTimeLimitExceeded):
            news._yfinance_news("NVDA")


def test_poll_news_passes_the_fetch_deadline():
    with patch("ingestion.news.poll_once", return_value=[]) as po, \
         patch("knowledge_loader.load_watchlist", return_value={}), \
         patch("tasks._log_ingest_coverage"), patch("tasks._log_news_dispatch_timing"), \
         patch("tasks._heartbeat_ok"):
        tasks.poll_news.run()
    assert po.call_args.kwargs["deadline_s"] == tasks._POLL_NEWS_FETCH_DEADLINE_S
    assert tasks._POLL_NEWS_FETCH_DEADLINE_S < tasks._POLL_NEWS_SOFT_LIMIT_S


def test_poll_news_passes_held_names_first():
    """Audit 2026-12-07 17:23 #2: held names go before the rotated rest."""
    with patch("ingestion.news.poll_once", return_value=[]) as po, \
         patch("tasks._held_tickers", return_value={"NVDA"}), \
         patch("knowledge_loader.load_watchlist", return_value={}), \
         patch("tasks._log_ingest_coverage"), patch("tasks._log_news_dispatch_timing"), \
         patch("tasks._heartbeat_ok"):
        tasks.poll_news.run()
    assert po.call_args.kwargs["first"] == {"NVDA"}


def test_held_names_lead_a_deadline_pass_and_are_never_cut():
    from ingestion import news
    clock = [0.0]

    def fetch(src, ticker, fn, *a):
        clock[0] += 100.0
        return []

    tickers = ["A", "B", "C", "D", "E", "F", "G", "H"]
    with patch("knowledge_loader.get_all_tickers", return_value=tickers), \
         patch("knowledge_loader.load_watchlist", return_value={}), \
         patch.object(news, "_feed_clock", side_effect=lambda: clock[0]), \
         patch.object(news, "_timed_fetch", side_effect=fetch), \
         patch.object(news, "_retry_rate_limited"), \
         patch("time.time", return_value=news._POLL_PERIOD_S * 1 + 1.0), \
         patch.object(news, "_log_feed_stats"), patch("time.sleep"):
        news.poll_once(deadline_s=350, first={"zz", "b"})
    # Rotated order C..H,A,B; B (held) moves to the front; 200 s each: B, C fetched.
    assert news._POLL_TIMES["first_n"] == 1
    assert news._POLL_TIMES["cut_tickers"] == ["D", "E", "F", "G", "H", "A"]
