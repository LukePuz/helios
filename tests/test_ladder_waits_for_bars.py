"""refresh_trade_ladder waits for the session's bars (audit 2026-12-08 13:23
#6); waits don't use up the error retries (review of 0bb210d3). No DB, no
broker, no real Redis."""
from unittest.mock import patch

import pytest
from celery.exceptions import Retry

import tasks

STALE = {"session": "2026-12-08", "tickers": 75, "stale": ["NVDA", "AVGO"]}
FRESH = {"session": "2026-12-08", "tickers": 75, "stale": []}


def _run(fresh, retries, waited=0, build=None):
    tasks.refresh_trade_ladder.push_request(retries=retries)
    try:
        with patch("tasks._ladder_stale_bars", return_value=fresh), \
             patch("agents.trade_ladder.refresh_all_ladders", **(build or {"return_value": 75})) as b, \
             patch("tasks._heartbeat_ok") as ok, patch("tasks._heartbeat_fail") as fail:
            try:
                tasks.refresh_trade_ladder.run(waited=waited)
                raised = None
            except Retry as e:
                raised = e
        return raised, b, ok, fail
    finally:
        tasks.refresh_trade_ladder.pop_request()


@pytest.mark.parametrize("waited", [0, 1])
def test_missing_bars_wait_without_building_or_failing(waited):
    with patch.object(tasks.refresh_trade_ladder, "retry", side_effect=Retry("wait")) as rt:
        raised, build, ok, fail = _run(STALE, waited, waited)
    assert raised is not None
    rt.assert_called_once_with(countdown=600, kwargs={"waited": waited + 1}, max_retries=waited + 1)
    build.assert_not_called(); ok.assert_not_called(); fail.assert_not_called()


def test_the_last_attempt_builds_anyway():
    raised, build, ok, fail = _run(STALE, 2, 2)
    assert raised is None
    build.assert_called_once(); ok.assert_called_once_with("trade_ladder", 75); fail.assert_not_called()


@pytest.mark.parametrize("fresh", [FRESH, {"error": "RuntimeError"},
                                   {"session": "2026-12-08", "tickers": 75, "error": "no_bar_dates_read"}])
def test_fresh_bars_or_an_unknown_read_build_at_once(fresh):
    with patch.object(tasks.refresh_trade_ladder, "retry") as rt:
        raised, build, ok, _ = _run(fresh, 0)
    assert raised is None
    rt.assert_not_called(); build.assert_called_once()


@pytest.mark.parametrize("waited,retries", [(0, 0), (2, 2)])
def test_a_failed_build_still_gets_two_retries_after_waits(waited, retries):
    with patch.object(tasks.refresh_trade_ladder, "retry", side_effect=Retry("err")) as rt:
        raised, _, _, fail = _run(STALE if waited == 2 else FRESH, retries, waited,
                                  build={"side_effect": RuntimeError("db")})
    assert raised is not None and fail.call_count == 1
    _, kw = rt.call_args
    assert kw["max_retries"] == waited + 2 and kw["kwargs"] == {"waited": waited} and kw["countdown"] == 300


def test_beat_calls_it_with_no_arguments():
    import inspect
    assert inspect.signature(tasks.refresh_trade_ladder.run).parameters["waited"].default == 0
    assert tasks.app.conf.beat_schedule["refresh-trade-ladder"].get("args") in (None, (), [])
