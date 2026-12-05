"""Record-only age class on each deferred entry the age rule expires
(tasks._deferred_age_class, stale_entry_age activity row; roadmap 04hg #2)."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

import tasks

ET = ZoneInfo("America/New_York")


def _et(y, m, d, hh, mm):
    return datetime(y, m, d, hh, mm, tzinfo=ET).astimezone(timezone.utc)


def test_friday_rth_to_monday_open_is_weekend_holiday():
    ac = tasks._deferred_age_class(_et(2026, 12, 4, 14, 0), _et(2026, 12, 7, 9, 31))
    assert ac["age_class"] == "weekend_holiday"
    assert ac["approved_session"] == "rth" and ac["approved_weekday"] == "Fri"
    assert ac["opens_passed"] == 1 and ac["non_trading_days"] == 2
    assert ac["now_session"] == "rth"


def test_after_close_to_next_open_is_overnight():
    ac = tasks._deferred_age_class(_et(2026, 12, 2, 17, 0), _et(2026, 12, 3, 9, 31))
    assert ac["age_class"] == "overnight" and ac["opens_passed"] == 1
    assert ac["approved_session"] == "after_close"


def test_rth_to_next_day_is_prior_session():
    ac = tasks._deferred_age_class(_et(2026, 12, 2, 15, 0), _et(2026, 12, 3, 9, 31))
    assert ac["age_class"] == "prior_session"


def test_two_opens_passed_is_multi_session():
    ac = tasks._deferred_age_class(_et(2026, 12, 1, 15, 0), _et(2026, 12, 3, 9, 31))
    assert ac["age_class"] == "multi_session" and ac["opens_passed"] == 2


def test_no_open_passed_is_same_session():
    ac = tasks._deferred_age_class(_et(2026, 12, 2, 9, 40), _et(2026, 12, 2, 15, 0))
    assert ac["age_class"] == "same_session" and ac["opens_passed"] == 0


def test_thanksgiving_counts_as_non_trading():
    ac = tasks._deferred_age_class(_et(2026, 11, 25, 17, 0), _et(2026, 11, 27, 9, 31))
    assert ac["non_trading_days"] == 1 and ac["age_class"] == "weekend_holiday"


def test_naive_timestamp_is_utc_and_bad_input_is_empty():
    naive = _et(2026, 12, 2, 17, 0).replace(tzinfo=None)
    assert tasks._deferred_age_class(naive, _et(2026, 12, 3, 9, 31))["age_class"] == "overnight"
    assert tasks._deferred_age_class(None) == {}
    assert tasks._deferred_age_class("2026-12-02") == {}


def _approval(hours_old):
    return {"id": 7, "ticker": "SNOW", "action": "OPEN", "status": "FAILED",
            "timestamp": datetime.now(timezone.utc) - timedelta(hours=hours_old)}


@pytest.fixture
def _claim():
    with patch("db.claim_deferred_entry_for_retry", return_value=True):
        yield


def test_expiry_writes_one_age_row(_claim):
    with patch("db.get_approval_by_id", return_value=_approval(60)), \
         patch("db.expire_failed_entry", return_value=True), \
         patch("db.log_activity") as act, \
         patch("execution.execute_approved") as execute, \
         patch("tasks.deep_analyze_event.apply_async") as analyse:
        tasks.retry_deferred_entry.run(7)
    rows = [c for c in act.call_args_list if c.args[0] == "stale_entry_age"]
    assert len(rows) == 1
    extra = rows[0].args[4]
    assert extra["approval_id"] == 7 and extra["age_h"] >= 59
    assert extra["age_class"] in {"multi_session", "weekend_holiday", "overnight",
                                  "prior_session", "same_session"}
    execute.assert_not_called()
    analyse.assert_called_once()


def test_lost_expiry_race_writes_no_row(_claim):
    with patch("db.get_approval_by_id", return_value=_approval(60)), \
         patch("db.expire_failed_entry", return_value=False), \
         patch("db.log_activity") as act, \
         patch("tasks.deep_analyze_event.apply_async"):
        tasks.retry_deferred_entry.run(7)
    assert not [c for c in act.call_args_list if c.args[0] == "stale_entry_age"]


def test_a_failing_record_does_not_stop_the_reanalysis(_claim):
    with patch("db.get_approval_by_id", return_value=_approval(60)), \
         patch("db.expire_failed_entry", return_value=True), \
         patch("tasks._deferred_age_class", side_effect=RuntimeError("x")), \
         patch("tasks.deep_analyze_event.apply_async") as analyse:
        tasks.retry_deferred_entry.run(7)
    analyse.assert_called_once()
