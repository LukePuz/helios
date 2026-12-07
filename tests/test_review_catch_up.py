"""A held review skipped for an unreadable positions read re-queues itself
the same session (limitations audit 2026-12-06 07:23 #1a)."""
from datetime import datetime, timezone
from unittest.mock import patch

import tasks

# Mon 2026-12-07 10:15 ET = 15:15 UTC
SLOT = datetime(2026, 12, 7, 15, 15, tzinfo=timezone.utc)


def _skip(**kw):
    kw.get("report", {})["skipped"] = "positions_unavailable"
    return []


def test_skipped_review_queues_a_catch_up():
    with patch("tasks._get_client"), patch("risk_manager.RiskManager"), \
         patch("tasks._log_exit_routes"), \
         patch("agents.crew.review_all_held_positions", side_effect=_skip), \
         patch("tasks._queue_review_catch_up") as q:
        tasks.review_positions.run()
    q.assert_called_once_with(None, 0)


def test_successful_catch_up_is_recorded_and_not_requeued():
    with patch("tasks._get_client"), patch("risk_manager.RiskManager"), \
         patch("tasks._log_exit_routes"), \
         patch("agents.crew.review_all_held_positions", return_value=[]), \
         patch("tasks._queue_review_catch_up") as q, \
         patch("tasks._log_review_catch_up_ran") as ran:
        with patch("tasks._review_catch_up_expired", return_value=False):
            tasks.review_positions.run(catch_up_of=SLOT.isoformat(), attempt=2)
    q.assert_not_called()
    ran.assert_called_once_with(SLOT.isoformat(), 2)


def test_plain_run_writes_no_catch_up_row():
    with patch("tasks._get_client"), patch("risk_manager.RiskManager"), \
         patch("tasks._log_exit_routes"), \
         patch("agents.crew.review_all_held_positions", return_value=[]), \
         patch("tasks._log_review_catch_up_ran") as ran:
        tasks.review_positions.run()
    ran.assert_not_called()


def test_queue_in_session_carries_the_slot():
    with patch("tasks.review_positions.apply_async") as aa:
        assert tasks._queue_review_catch_up(None, 0, now=SLOT) is True
    kw = aa.call_args.kwargs
    assert kw["countdown"] == 1800
    assert kw["queue"] == tasks.LLM_QUEUE_HELD and kw["expires"] == 3600
    assert kw["kwargs"] == {"catch_up_of": SLOT.isoformat(), "attempt": 1}
    with patch("tasks.review_positions.apply_async") as aa:
        tasks._queue_review_catch_up("x", 3, now=SLOT)
    assert aa.call_args.kwargs["kwargs"] == {"catch_up_of": "x", "attempt": 4}


def test_no_catch_up_after_the_cut_off_off_hours_or_when_off():
    late = datetime(2026, 12, 7, 20, 1, tzinfo=timezone.utc)     # 15:01 ET -> 15:31
    pre = datetime(2026, 12, 7, 13, 0, tzinfo=timezone.utc)      # 08:00 ET -> 08:30
    sat = datetime(2026, 12, 5, 16, 0, tzinfo=timezone.utc)
    at_cut = datetime(2026, 12, 7, 20, 0, tzinfo=timezone.utc)   # 15:00 -> 15:30 ok
    with patch("tasks.review_positions.apply_async") as aa:
        assert tasks._queue_review_catch_up(None, 0, now=late) is False
        assert tasks._queue_review_catch_up(None, 0, now=pre) is False
        assert tasks._queue_review_catch_up(None, 0, now=sat) is False
        assert tasks._queue_review_catch_up(None, 0, now=at_cut) is True
        with patch("config.HELD_REVIEW_CATCH_UP_ENABLED", False):
            assert tasks._queue_review_catch_up(None, 0, now=SLOT) is False
    assert aa.call_count == 1


def test_queue_never_raises():
    with patch("tasks.review_positions.apply_async", side_effect=RuntimeError("broker")):
        assert tasks._queue_review_catch_up(None, 0, now=SLOT) is False


def test_ran_row_has_the_delay():
    with patch("db.log_activity_queued") as q:
        tasks._log_review_catch_up_ran(SLOT.isoformat(), 3)
    stage, sym, msg, sent, x = q.call_args.args
    assert stage == "review_catch_up" and sym == "PORTFOLIO" and x["attempt"] == 3
    assert x["catch_up_of"] == SLOT.isoformat() and isinstance(x["delay_min"], float)
    with patch("db.log_activity_queued", side_effect=RuntimeError("db")):
        tasks._log_review_catch_up_ran("bad", 1)


def test_driver_reports_the_skip():
    from unittest.mock import MagicMock
    from agents import crew
    report = {}
    with patch("ibkr.IBKRClient", return_value=MagicMock()), \
         patch("agents.crew._get_positions", return_value=None), \
         patch("agents.crew.log_review_skipped"), \
         patch("agents.crew._positions_unavailable_alert"):
        assert crew.review_all_held_positions(report=report) == []
    assert report == {"skipped": "positions_unavailable"}


def test_late_pickup_does_nothing():
    with patch("tasks._review_catch_up_expired", return_value=True), \
         patch("agents.crew.review_all_held_positions") as review:
        tasks.review_positions.run(catch_up_of=SLOT.isoformat(), attempt=1)
    review.assert_not_called()


def test_expiry_check():
    assert tasks._review_catch_up_expired(SLOT) is False                     # 10:15 ET Mon
    assert tasks._review_catch_up_expired(
        datetime(2026, 12, 7, 20, 31, tzinfo=timezone.utc)) is True          # 15:31 ET
    assert tasks._review_catch_up_expired(
        datetime(2026, 12, 8, 13, 0, tzinfo=timezone.utc)) is True           # 08:00 ET
    with patch("config.HELD_REVIEW_CATCH_UP_LAST_ET", "bad"):
        assert tasks._review_catch_up_expired(SLOT) is True
