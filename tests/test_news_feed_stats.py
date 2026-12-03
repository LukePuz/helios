"""Per-feed counts and failures for each news poll, so a feed that fails or
dries up shows in the logs (audit 2026-11-07 03:08 #5). Log-only."""
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import MagicMock, patch

from ingestion import news


def _rss(n):
    pub = format_datetime(datetime.now(timezone.utc) - timedelta(hours=1))
    items = "".join(f"<item><title>Nvidia headline {i}</title><link>https://x/{i}</link>"
                    f"<pubDate>{pub}</pubDate></item>" for i in range(n))
    return MagicMock(content=f"<rss><channel>{items}</channel></rss>".encode(), raise_for_status=lambda: None)


def _fresh(**patches):
    news._FEED_STATS.clear()
    return (patch("ingestion.news._is_seen", return_value=False),
            patch("ingestion.news._is_seen_title", return_value=False))


def test_google_counts_raw_and_returned_and_a_failure():
    a, b = _fresh()
    with a, b, patch("ingestion.news.requests.get", return_value=_rss(3)):
        news._google_news_rss("NVDA", "Nvidia")
    with a, b, patch("ingestion.news.requests.get", side_effect=TimeoutError("slow")):
        news._google_news_rss("AMD", "AMD")
    st = news._FEED_STATS["google_news"]
    assert (st["tickers"], st["raw"], st["returned"], st["failed"]) == (2, 3, 3, 1)
    assert st["first_error"] == "AMD: TimeoutError: slow"


def test_yfinance_failure_is_counted():
    a, b = _fresh()
    with a, b, patch("ingestion.news.yf.Ticker", side_effect=RuntimeError("blocked")):
        assert news._yfinance_news("NVDA") == []
    st = news._FEED_STATS["yfinance"]
    assert st["failed"] == 1 and st["tickers"] == 1 and "blocked" in st["first_error"]


def _poll_with(y, g, caplog, clock=lambda: 0.0):
    with patch("knowledge_loader.get_all_tickers", return_value=["NVDA", "AMD"]), \
         patch("knowledge_loader.load_watchlist", return_value={}), \
         patch("ingestion.news._yfinance_news", side_effect=y), \
         patch("ingestion.news._google_news_rss", side_effect=g), \
         patch("ingestion.news._feed_clock", side_effect=clock), \
         patch("ingestion.news.time.sleep"), caplog.at_level("INFO"):
        news.poll_once()


def test_poll_logs_one_line_and_warns_when_a_feed_failed_for_every_ticker(caplog):
    def y(t):
        news._note_feed("yfinance", t, error=RuntimeError("blocked"))
        return []

    def g(t, company=""):
        news._note_feed("google_news", t, raw=4, returned=1)
        return []
    _poll_with(y, g, caplog)
    assert ("News feeds this poll (log-only): google_news tickers 2 raw 8 returned 2 failed 0 "
            "wall 0.0s max 0.0s NVDA; yfinance tickers 2 raw 0 returned 0 failed 2") in caplog.text
    assert ("first: NVDA: RuntimeError: blocked) wall 0.0s max 0.0s NVDA; "
            "poll loop wall 0.0s, slowest ticker NVDA 0.0s") in caplog.text
    warns = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(warns) == 1 and "yfinance failed for all 2" in warns[0].getMessage()
    assert "NVDA: RuntimeError: blocked" in warns[0].getMessage()


def test_a_partial_failure_does_not_warn(caplog):
    def y(t):
        news._note_feed("yfinance", t, raw=0 if t == "AMD" else 3,
                        error=RuntimeError("x") if t == "AMD" else None)
        return []

    def g(t, company=""):
        news._note_feed("google_news", t, raw=1)
        return []
    _poll_with(y, g, caplog)
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_a_feed_that_reads_nothing_for_every_ticker_warns(caplog):
    def y(t):
        news._note_feed("yfinance", t, raw=0, returned=0)
        return []

    def g(t, company=""):
        news._note_feed("google_news", t, raw=2 if t == "NVDA" else 0)
        return []
    _poll_with(y, g, caplog)
    warns = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert warns == ["News feed yfinance read no items for any of 2 ticker(s) this poll (0 failed)"]


def test_failures_are_counted_by_exception_type():
    a, b = _fresh()
    with a, b, patch("ingestion.news.requests.get", side_effect=TimeoutError("slow")):
        news._google_news_rss("AMD", "AMD")
        news._google_news_rss("INTC", "Intel")
    with a, b, patch("ingestion.news.requests.get", side_effect=ConnectionError("reset")):
        news._google_news_rss("MU", "Micron")
    st = news._FEED_STATS["google_news"]
    assert st["by_type"] == {"TimeoutError": 2, "ConnectionError": 1}
    assert st["first_error"] == "AMD: TimeoutError: slow"


def test_a_partial_failure_puts_the_types_and_first_error_on_the_info_line(caplog):
    def y(t):
        news._note_feed("yfinance", t, raw=2)
        return []

    def g(t, company=""):
        news._note_feed("google_news", t, raw=0 if t == "AMD" else 5, returned=1,
                        error=TimeoutError("read timed out") if t == "AMD" else None)
        return []
    _poll_with(y, g, caplog)
    infos = [r.getMessage() for r in caplog.records if r.levelname == "INFO"
             and r.getMessage().startswith("News feeds this poll")]
    assert infos == ["News feeds this poll (log-only): google_news tickers 2 raw 5 returned 2 "
                     "failed 1 (by type: TimeoutError 1; first: AMD: TimeoutError: read timed out) "
                     "wall 0.0s max 0.0s NVDA; "
                     "yfinance tickers 2 raw 4 returned 0 failed 0 wall 0.0s max 0.0s NVDA; "
                     "poll loop wall 0.0s, slowest ticker NVDA 0.0s"]
    assert not [r for r in caplog.records if r.levelname == "WARNING"]


def test_types_are_listed_most_first_then_by_name():
    news._FEED_STATS.clear()
    news._note_feed("google_news", "X", error=KeyError("c"))
    st = news._FEED_STATS["google_news"]
    news._note_feed("google_news", "Y", error=ValueError("d"))
    news._note_feed("google_news", "Z", error=KeyError("e"))
    assert news._feed_failures(st).startswith(" (by type: KeyError 2, ValueError 1; first: X: KeyError:")
    news._FEED_STATS.clear()
    news._note_feed("google_news", "X", error=ValueError("c"))
    news._note_feed("google_news", "Y", error=KeyError("d"))
    assert news._feed_failures(news._FEED_STATS["google_news"]).startswith(
        " (by type: KeyError 1, ValueError 1;")


def test_no_failure_leaves_the_info_line_as_it_was():
    news._FEED_STATS.clear()
    news._note_feed("google_news", "NVDA", raw=3, returned=1)
    assert news._feed_failures(news._FEED_STATS["google_news"]) == ""
    assert news._feed_failures({"failed": 0}) == ""


def test_the_fetch_itself_is_unchanged():
    """Log-only: the same single request with the same timeout, [] on a failure."""
    a, b = _fresh()
    with a, b, patch("ingestion.news.requests.get", side_effect=TimeoutError("slow")) as get:
        assert news._google_news_rss("AMD", "AMD") == []
    assert get.call_count == 1 and get.call_args.kwargs["timeout"] == 10


def _scripted_clock(times):
    it = iter(times)
    return lambda: next(it)


def test_each_feed_logs_its_wall_time_and_slowest_ticker_and_the_poll_its_slowest_ticker(caplog):
    """The clock is read: loop start; per ticker: ticker start, yfinance
    start/end, google start/end, ticker end; loop end (audit 2026-11-26
    10:53 #4). NVDA: yfinance 1.5 s, google 4.0 s, ticker 6.0 s (sleeps
    included); AMD: yfinance 2.5 s, google 1.0 s, ticker 4.0 s."""
    def y(t):
        news._note_feed("yfinance", t, raw=1)
        return []

    def g(t, company=""):
        news._note_feed("google_news", t, raw=1)
        return []
    clock = _scripted_clock([100.0,
                             100.0, 100.0, 101.5, 101.6, 105.6, 106.0,
                             106.0, 106.0, 108.5, 108.6, 109.6, 110.0,
                             111.0])
    _poll_with(y, g, caplog, clock=clock)
    infos = [r.getMessage() for r in caplog.records if r.getMessage().startswith("News feeds this poll")]
    assert infos == ["News feeds this poll (log-only): "
                     "google_news tickers 2 raw 2 returned 0 failed 0 wall 5.0s max 4.0s NVDA; "
                     "yfinance tickers 2 raw 2 returned 0 failed 0 wall 4.0s max 2.5s AMD; "
                     "poll loop wall 11.0s, slowest ticker NVDA 6.0s"]


def test_a_fetch_that_raises_is_still_timed_and_the_error_passes_through():
    news._FEED_TIMES.clear()
    clock = _scripted_clock([10.0, 12.5])

    def boom(t):
        raise RuntimeError("x")
    with patch("ingestion.news._feed_clock", side_effect=clock):
        try:
            news._timed_fetch("yfinance", "NVDA", boom, "NVDA")
        except RuntimeError:
            pass
        else:
            raise AssertionError("the fetch's exception was swallowed")
    assert news._FEED_TIMES["yfinance"] == {"wall_s": 2.5, "max_s": 2.5, "max_ticker": "NVDA"}


def test_a_feed_without_timing_keeps_the_line_as_it_was():
    news._FEED_TIMES.clear()
    news._POLL_TIMES.clear()
    assert news._feed_timing("yfinance") == "" and news._poll_timing() == ""


def test_the_fetches_stay_sequential_in_ticker_order():
    calls = []

    def y(t):
        calls.append(("y", t))
        return []

    def g(t, company=""):
        calls.append(("g", t))
        return []
    with patch("knowledge_loader.get_all_tickers", return_value=["NVDA", "AMD"]), \
         patch("knowledge_loader.load_watchlist", return_value={}), \
         patch("ingestion.news._yfinance_news", side_effect=y), \
         patch("ingestion.news._google_news_rss", side_effect=g), \
         patch("ingestion.news.time.sleep") as sl:
        news.poll_once()
    assert calls == [("y", "NVDA"), ("g", "NVDA"), ("y", "AMD"), ("g", "AMD")]
    assert [c.args[0] for c in sl.call_args_list] == [0.1, 0.3, 0.1, 0.3]
