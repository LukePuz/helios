"""Held-name screening priority (config.SCREEN_HELD_PRIORITY_ENABLED,
limitations audit 2026-12-06 09:23 #2b): tasks._screen_queue_for /
_dispatch_event and the screen worker's queue list. No broker, no DB."""
from unittest.mock import patch

import pytest

import config
import process_manager
import tasks


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    monkeypatch.setitem(tasks._screen_held_cache, "at", None)
    monkeypatch.setitem(tasks._screen_held_cache, "held", frozenset())


def test_shipped_default_is_off():
    src = open(config.__file__, encoding="utf-8").read()
    assert "\nSCREEN_HELD_PRIORITY_ENABLED = False\n" in src


def test_off_routes_everything_to_screen_without_a_read():
    with patch("config.SCREEN_HELD_PRIORITY_ENABLED", False), \
         patch("tasks._held_tickers", side_effect=AssertionError("read")):
        assert tasks._screen_queue_for({"ticker": "NVDA"}) == tasks.SCREEN_QUEUE


@pytest.mark.parametrize("event,held,expected", [
    ({"ticker": "NVDA"}, {"NVDA"}, "held_screen"),
    ({"ticker": "nvda"}, {"NVDA"}, "held_screen"),
    ({"ticker": "AMD"}, {"NVDA"}, "screen"),
    ({"ticker": None}, {"NVDA"}, "screen"),
    ({}, {"NVDA"}, "screen"),
    ({"ticker": "NVDA"}, set(), "screen"),     # _held_tickers' failure value
])
def test_on_routes_held_tickers_first(event, held, expected):
    with patch("config.SCREEN_HELD_PRIORITY_ENABLED", True), \
         patch("tasks._held_tickers", return_value=held):
        assert tasks._screen_queue_for(event) == expected


def test_on_a_raise_falls_back_to_screen():
    with patch("config.SCREEN_HELD_PRIORITY_ENABLED", True), \
         patch("tasks._held_tickers", side_effect=RuntimeError("db")):
        assert tasks._screen_queue_for({"ticker": "NVDA"}) == "screen"


@pytest.mark.parametrize("on,expected", [(False, "screen"), (True, "held_screen")])
def test_dispatch_uses_the_queue_and_keeps_the_expiry(on, expected):
    with patch("config.SCREEN_HELD_PRIORITY_ENABLED", on), \
         patch("tasks._held_tickers", return_value={"NVDA"}), \
         patch.object(tasks.screen_event, "apply_async") as aa:
        tasks._dispatch_event({"ticker": "NVDA", "source": "news"})
    kw = aa.call_args.kwargs
    assert kw["queue"] == expected and kw["expires"] == tasks.SCREEN_EVENT_EXPIRES_SECONDS


def test_screen_worker_consumes_both_queues_held_first_and_sorted():
    cmd = process_manager.SERVICES["celery_screen_worker"]["cmd"]
    queues = cmd[cmd.index("-Q") + 1].split(",")
    assert queues == [tasks.SCREEN_QUEUE_HELD, tasks.SCREEN_QUEUE]
    # queue_order_strategy "sorted" drains in name order: the held queue
    # must sort first.
    assert sorted(queues)[0] == tasks.SCREEN_QUEUE_HELD
    assert tasks.app.conf.broker_transport_options["queue_order_strategy"] == "sorted"


def test_kombu_sorted_cycle_hands_out_held_screen_first():
    from kombu.utils.scheduling import cycle_by_name
    cyc = cycle_by_name("sorted")()
    cyc.update(["screen", "held_screen"])
    assert cyc.consume(2) == ["held_screen", "screen"]


def test_held_set_is_read_once_per_ttl(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr("time.monotonic", lambda: clock[0])
    with patch("config.SCREEN_HELD_PRIORITY_ENABLED", True), \
         patch("tasks._held_tickers", return_value={"NVDA"}) as read:
        for _ in range(5):
            assert tasks._screen_queue_for({"ticker": "NVDA"}) == "held_screen"
        assert read.call_count == 1
        clock[0] += tasks._SCREEN_HELD_CACHE_TTL_S + 1
        tasks._screen_queue_for({"ticker": "AMD"})
        assert read.call_count == 2


def test_dispatch_still_enqueues_and_marks_seen_when_the_read_raises():
    with patch("config.SCREEN_HELD_PRIORITY_ENABLED", True), \
         patch("tasks._held_tickers", side_effect=RuntimeError("db")), \
         patch.object(tasks.screen_event, "apply_async") as aa, \
         patch("db.mark_seen") as seen:
        tasks._dispatch_event({"ticker": "NVDA", "source": "news", "_seen_key": "k1"})
    assert aa.call_args.kwargs["queue"] == "screen"
    seen.assert_called_once_with("news", "k1")


@pytest.mark.parametrize("event", [{"ticker": 123}, {"ticker": ["NVDA"]}])
def test_odd_tickers_go_to_screen(event):
    with patch("config.SCREEN_HELD_PRIORITY_ENABLED", True), \
         patch("tasks._held_tickers", return_value={"NVDA", "123"}):
        assert tasks._screen_queue_for(event) in ("screen", "held_screen")


def test_held_lane_events_write_one_screen_lane_row():
    with patch("config.SCREEN_HELD_PRIORITY_ENABLED", True), \
         patch("tasks._held_tickers", return_value={"NVDA"}), \
         patch.object(tasks.screen_event, "apply_async"), \
         patch("db.mark_seen"), \
         patch("db.log_activity_queued") as q:
        tasks._dispatch_event({"ticker": "NVDA", "source": "news", "title": "T" * 300,
                               "_seen_key": "k1"})
        tasks._dispatch_event({"ticker": "AMD", "source": "news", "_seen_key": "k2"})
    rows = [c.args for c in q.call_args_list if c.args[0] == "screen_lane"]
    assert len(rows) == 1
    stage, ticker, msg, sentiment, x = rows[0]
    assert ticker == "NVDA" and x["lane"] == "held_screen" and x["source"] == "news"
    assert x["seen_keys"] == [["news", "k1"]] and len(x["title"]) == 200


def test_switch_off_writes_no_lane_row():
    with patch("config.SCREEN_HELD_PRIORITY_ENABLED", False), \
         patch.object(tasks.screen_event, "apply_async"), \
         patch("db.log_activity_queued") as q:
        tasks._dispatch_event({"ticker": "NVDA", "source": "news"})
    assert not [c for c in q.call_args_list if c.args and c.args[0] == "screen_lane"]


def test_lane_record_never_raises():
    with patch("db.log_activity_queued", side_effect=RuntimeError("queue")):
        tasks._record_screen_lane({"ticker": "NVDA"}, [("news", "k")])
