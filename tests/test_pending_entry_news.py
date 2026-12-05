"""Pending entry news record (audit 2026-12-04 09:23 #1, roadmap 04ha): record only."""
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import tasks


def _conn(row):
    cur = MagicMock()
    cur.fetchone.return_value = row
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    return conn, cur


def test_counts_since_approval_into_activity():
    conn, cur = _conn((27, 0, 3))
    appr = {"id": 179, "ticker": "AMZN", "action": "OPEN",
            "timestamp": datetime.now(timezone.utc) - timedelta(hours=17.3)}
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"), \
         patch("db.log_activity") as act:
        rec = tasks._pending_entry_news(appr)
    assert rec["screened"] == 27 and rec["passed"] == 0 and rec["new_fact"] == 3
    assert rec["hours_since_approval"] == 17.3
    assert cur.execute.call_args_list[0].args[0].startswith("SET LOCAL statement_timeout")
    sql, params = cur.execute.call_args.args
    assert "SCREENED_IN" in sql and params[0] == "AMZN" and params[2] == appr["timestamp"]
    assert act.call_args.args[0] == "pending_entry_news" and act.call_args.args[1] == "AMZN"


def test_naive_timestamp_is_utc_and_failures_never_raise():
    conn, _ = _conn((1, 1, 1))
    appr = {"id": 1, "ticker": "X", "timestamp": datetime.now() - timedelta(hours=1)}
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"), patch("db.log_activity"):
        assert tasks._pending_entry_news(appr) is not None
    with patch("db._get_conn", side_effect=RuntimeError("db")):
        assert tasks._pending_entry_news(appr) is None
    assert tasks._pending_entry_news({"ticker": "X"}) is None


def test_records_only_on_the_first_retry_of_a_failed_approval():
    appr = {"id": 5, "ticker": "X", "status": "FAILED", "status_reason": "",
            "timestamp": datetime.now(timezone.utc)}
    stop = RuntimeError("stop here")       # end the task right after the record point
    with patch("db.get_approval_by_id", return_value=appr), \
         patch("tasks._note_deferred_retry_ran"), \
         patch("tasks._approval_age_hours", side_effect=stop), \
         patch("tasks._pending_entry_news") as rec:
        for kw in ({"gap_retry_attempt": 2}, {"price_retry_attempt": 2}, {"recheck_attempt": 2}):
            try:
                tasks.retry_deferred_entry.run(5, **kw)
            except RuntimeError:
                pass
        rec.assert_not_called()
        try:
            tasks.retry_deferred_entry.run(5)
        except RuntimeError:
            pass
        rec.assert_called_once_with(appr)


def test_a_handled_approval_is_not_recorded():
    with patch("db.get_approval_by_id", return_value={"id": 5, "status": "EXECUTED"}), \
         patch("tasks._pending_entry_news") as rec:
        tasks.retry_deferred_entry.run(5)
    rec.assert_not_called()
