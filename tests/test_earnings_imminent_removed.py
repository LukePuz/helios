"""upsert_earnings_date logs a WARNING when replace_future removes a date
within IMMINENT_EARNINGS_DAYS (audit 2026-12-01 19:53 #5). Log only."""
import logging
from datetime import date
from unittest.mock import MagicMock, patch

import db

TODAY = date(2026, 12, 1)


def _cur(held_row):
    cur = MagicMock()
    cur.fetchone.return_value = held_row
    return cur


def _run(gone, held_row=(1,), caplog=None):
    with patch("agents.catalyst_time.today_et", return_value=TODAY), caplog.at_level(logging.WARNING):
        cur = _cur(held_row)
        db._warn_imminent_earnings_removed(cur, "ZS", date(2027, 2, 25), gone)
    return cur


def test_a_date_within_three_days_is_warned_with_held(caplog):
    _run([date(2026, 12, 2)], caplog=caplog)
    assert "imminent earnings date removed: 2026-12-02" in caplog.text
    assert "held=True" in caplog.text


def test_unheld_and_string_dates(caplog):
    _run(["2026-12-04"], held_row=None, caplog=caplog)
    assert "2026-12-04" in caplog.text and "held=False" in caplog.text


def test_a_far_date_is_not_warned_and_reads_nothing(caplog):
    cur = _run([date(2026, 12, 9)], caplog=caplog)
    assert "imminent" not in caplog.text
    cur.execute.assert_not_called()


def test_a_failed_held_read_still_warns(caplog):
    cur = _cur(None)
    cur.execute.side_effect = [None, RuntimeError("boom"), None]
    with patch("agents.catalyst_time.today_et", return_value=TODAY), caplog.at_level(logging.WARNING):
        db._warn_imminent_earnings_removed(cur, "ZS", date(2027, 2, 25), [date(2026, 12, 3)])
    assert "held=None" in caplog.text


def test_upsert_calls_the_check_with_the_removed_dates():
    conn, cur = MagicMock(), MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    cur.fetchall.return_value = [(date(2026, 12, 2),)]
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"), \
         patch("db._warn_imminent_earnings_removed") as w:
        db.upsert_earnings_date("ZS", date(2027, 2, 25), replace_future=True)
    w.assert_called_once()
    assert w.call_args.args[1:] == ("ZS", date(2027, 2, 25), [date(2026, 12, 2)])
