"""Per-poll record of how long each ticker's news waited between its own
fetch and the batch dispatch (audit 2026-12-06 09:23 #2c). Record only."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import tasks
from ingestion import news


def test_row_has_per_ticker_waits():
    t0 = (datetime.now(timezone.utc) - timedelta(seconds=400)).isoformat()
    items = [{"ticker": "ANET", "title": "a"}, {"ticker": "ANET", "title": "b"},
             {"ticker": "NVDA", "title": "c"}]
    with patch("db.log_activity_queued") as q:
        tasks._log_news_dispatch_timing(items, {"ANET": t0})
    stage, _, msg, _, x = q.call_args.args
    assert stage == "news_dispatch_timing" and x["n_items"] == 3
    assert x["tickers"]["ANET"]["n"] == 2 and x["tickers"]["ANET"]["wait_s"] >= 399
    assert x["tickers"]["NVDA"]["wait_s"] is None and x["max_wait_s"] >= 399
    assert "longest wait" in msg


def test_no_items_no_row_and_never_raises():
    with patch("db.log_activity_queued") as q:
        tasks._log_news_dispatch_timing([], {})
    q.assert_not_called()
    with patch("db.log_activity_queued", side_effect=RuntimeError("db")):
        tasks._log_news_dispatch_timing([{"ticker": "X"}], {"X": "bad"})


def test_poll_once_stamps_each_ticker_and_clears(monkeypatch):
    monkeypatch.setattr("knowledge_loader.get_all_tickers", lambda: ["AAA", "BBB"])
    monkeypatch.setattr("knowledge_loader.load_watchlist", lambda: {})
    monkeypatch.setattr(news, "_timed_fetch", lambda *a, **k: [])
    monkeypatch.setattr(news, "_retry_rate_limited", lambda *a, **k: None)
    monkeypatch.setattr(news, "_log_feed_stats", lambda: None)
    monkeypatch.setattr(news.time, "sleep", lambda s: None)
    news._FETCHED_AT["OLD"] = "x"
    news.poll_once()
    assert set(news._FETCHED_AT) == {"AAA", "BBB"}
    datetime.fromisoformat(news._FETCHED_AT["AAA"])


def test_poll_news_writes_the_record_after_dispatch(monkeypatch):
    order = []
    monkeypatch.setattr("ingestion.news.poll_once", lambda deadline_s=None, first=None: [{"ticker": "NVDA", "title": "t"}])
    monkeypatch.setattr("knowledge_loader.load_watchlist", lambda: {})
    monkeypatch.setattr(tasks, "_log_ingest_coverage", lambda *a, **k: None)
    monkeypatch.setattr(tasks, "_dispatch_event", lambda e: order.append("dispatch"))
    monkeypatch.setattr(tasks, "_log_news_dispatch_timing", lambda i, f, d=None: order.append(("timing", d)))
    monkeypatch.setattr(tasks, "_heartbeat_ok", lambda *a: None)
    with patch("db.log_news_item"):
        tasks.poll_news.run()
    assert order == ["dispatch", ("timing", None)]


def _poll_fixture(monkeypatch, feeds):
    monkeypatch.setattr("knowledge_loader.get_all_tickers", lambda: list(feeds))
    monkeypatch.setattr("knowledge_loader.load_watchlist", lambda: {})
    calls = {}

    def fetch(source, ticker, fn, *a):
        if source != "yfinance":
            return []
        return [dict(x) for x in feeds[ticker]]
    monkeypatch.setattr(news, "_timed_fetch", fetch)
    monkeypatch.setattr(news, "_log_feed_stats", lambda: None)
    monkeypatch.setattr(news.time, "sleep", lambda s: None)
    return calls


def test_poll_once_hands_each_tickers_new_items_once(monkeypatch):
    feeds = {"AAA": [{"ticker": "AAA", "title": "x"}, {"ticker": "AAA", "title": "x"}],
             "BBB": [], "CCC": [{"ticker": "CCC", "title": "y"}]}
    _poll_fixture(monkeypatch, feeds)
    late = {"ticker": "BBB", "title": "retried"}
    monkeypatch.setattr(news, "_retry_rate_limited", lambda c, k, all_items: all_items.append(late))
    seen = []
    out = news.poll_once(on_ticker=lambda t, items: seen.append((t, [i["title"] for i in items])))
    assert seen == [("AAA", ["x"]), ("CCC", ["y"])]       # deduped, empty ticker skipped
    assert [i["title"] for i in out] == ["x", "y", "retried"]


def test_poll_once_survives_a_failing_callback(monkeypatch):
    _poll_fixture(monkeypatch, {"AAA": [{"ticker": "AAA", "title": "x"}],
                                "BBB": [{"ticker": "BBB", "title": "z"}]})
    monkeypatch.setattr(news, "_retry_rate_limited", lambda *a, **k: None)

    def boom(t, items):
        raise RuntimeError("dispatch")
    out = news.poll_once(on_ticker=boom)
    assert [i["title"] for i in out] == ["x", "z"]


def _poll_news(monkeypatch, enabled, items_by_ticker, retry_items=()):
    import config
    monkeypatch.setattr(config, "NEWS_PER_TICKER_DISPATCH_ENABLED", enabled)
    sent, timing = [], {}

    def fake_poll(on_ticker=None, deadline_s=None, first=None):
        out = []
        for t, items in items_by_ticker.items():
            out += items
            if on_ticker is not None:
                on_ticker(t, items)
                sent.append(("loop-end", t))
        return out + list(retry_items)
    monkeypatch.setattr("ingestion.news.poll_once", fake_poll)
    monkeypatch.setattr("knowledge_loader.load_watchlist", lambda: {})
    monkeypatch.setattr(tasks, "_log_ingest_coverage", lambda *a, **k: None)
    monkeypatch.setattr(tasks, "_dispatch_event", lambda e: sent.append(e["title"]))
    monkeypatch.setattr(tasks, "_log_news_dispatch_timing",
                        lambda i, f, d=None: timing.update(items=len(i), d=d))
    monkeypatch.setattr(tasks, "_heartbeat_ok", lambda *a: None)
    with patch("db.log_news_item"):
        tasks.poll_news.run()
    return sent, timing


def test_off_dispatches_after_the_loop(monkeypatch):
    sent, timing = _poll_news(monkeypatch, False, {"AAA": [{"ticker": "AAA", "title": "a"}],
                                                   "BBB": [{"ticker": "BBB", "title": "b"}]})
    assert sent == ["a", "b"] and timing == {"items": 2, "d": None}


def test_on_dispatches_each_ticker_in_the_loop_and_the_retry_pass_after(monkeypatch):
    sent, timing = _poll_news(monkeypatch, True,
                              {"AAA": [{"ticker": "AAA", "title": "a"}],
                               "BBB": [{"ticker": "BBB", "title": "b"}]},
                              retry_items=[{"ticker": "CCC", "title": "c"}])
    assert sent == ["a", ("loop-end", "AAA"), "b", ("loop-end", "BBB"), "c"]
    assert timing["items"] == 3 and set(timing["d"]) == {"AAA", "BBB"}


def test_timing_uses_each_tickers_own_dispatch_time():
    t0 = datetime.now(timezone.utc) - timedelta(seconds=400)
    items = [{"ticker": "AAA"}, {"ticker": "BBB"}]
    with patch("db.log_activity_queued") as q:
        tasks._log_news_dispatch_timing(
            items, {"AAA": t0.isoformat(), "BBB": t0.isoformat()},
            {"AAA": (t0 + timedelta(seconds=5)).isoformat()})
    x = q.call_args.args[4]["tickers"]
    assert x["AAA"] == {"n": 1, "fetched_at": t0.isoformat(), "wait_s": 5.0, "per_ticker": True}
    assert x["BBB"]["per_ticker"] is False and x["BBB"]["wait_s"] >= 399
