"""The stop-record writers inside execution._record_placed_stop's writes
lists pass strict=True, so a failed UPDATE reaches the helper and its
"STOP RECORD NOT UPDATED" log and alert (before, the writers rolled back,
logged and returned, and the helper saw success). Every other caller keeps
strict=False and the old swallow. Nothing is placed, cancelled or retried
because of it."""
import inspect
import os
import re
from unittest.mock import MagicMock, call, patch

import pytest

import db
import execution
import risk_manager

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WRITERS = {
    "set_stop_broker_order_id": ("NVDA", 5),
    "set_trail_params": ("NVDA", 7.0, None),
    "mark_profit_target_taken": ("NVDA", 100.0),
    "update_trailing_stop": ("NVDA", 95.0, 101.0),
}


class UpdateFailed(Exception):
    pass


def _failing_conn():
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value.execute.side_effect = UpdateFailed("update failed")
    return conn


def _sent(send, text):
    return sum(text in c[0][0] for c in send.call_args_list)


@pytest.fixture(autouse=True)
def _in_market_hours(monkeypatch):
    import market_data
    monkeypatch.setattr(market_data, "is_market_hours", lambda *a, **k: True)


# ── the writers ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", sorted(WRITERS))
def test_strict_reraises_after_rollback_and_put_conn(name):
    conn = _failing_conn()
    with patch("db._get_conn", return_value=conn), patch("db._put_conn") as put:
        with pytest.raises(UpdateFailed):
            getattr(db, name)(*WRITERS[name], strict=True)
    conn.rollback.assert_called_once()
    conn.commit.assert_not_called()
    put.assert_called_once_with(conn)


@pytest.mark.parametrize("name", sorted(WRITERS))
def test_non_strict_still_swallows_and_logs(name, caplog):
    conn = _failing_conn()
    with patch("db._get_conn", return_value=conn), patch("db._put_conn") as put:
        assert getattr(db, name)(*WRITERS[name]) is None
    conn.rollback.assert_called_once()
    put.assert_called_once_with(conn)
    assert f"{name} failed" in caplog.text


@pytest.mark.parametrize("name", sorted(WRITERS))
def test_strict_defaults_to_false(name):
    p = inspect.signature(getattr(db, name)).parameters["strict"]
    assert p.default is False


@pytest.mark.parametrize("name", sorted(WRITERS))
def test_strict_success_commits_and_returns_none(name):
    conn = MagicMock()
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
        assert getattr(db, name)(*WRITERS[name], strict=True) is None
    conn.commit.assert_called_once()
    conn.rollback.assert_not_called()


# ── the callers ──────────────────────────────────────────────────────────

_LAMBDA = re.compile(r"lambda:\s*db\.(" + "|".join(WRITERS) + r")\(")


def _lambda_calls(path):
    """Each `lambda: db.<writer>(...)` call text in the file, to its closing
    parenthesis."""
    src = open(os.path.join(ROOT, path)).read()
    out = []
    for m in _LAMBDA.finditer(src):
        depth, i = 1, m.end()
        while depth:
            depth += {"(": 1, ")": -1}.get(src[i], 0)
            i += 1
        out.append(src[m.start():i])
    return out


@pytest.mark.parametrize("path", ["execution.py", "risk_manager.py"])
def test_every_writer_lambda_passes_strict(path):
    calls = _lambda_calls(path)
    assert calls
    missing = [c for c in calls if "strict=True" not in c]
    assert missing == []


@pytest.mark.parametrize("path", ["execution.py", "risk_manager.py", "main.py", "tasks.py"])
def test_no_direct_call_of_the_new_strict_writers_passes_strict(path):
    # strict on these three is only for the writes handed to
    # _record_placed_stop (update_trailing_stop had strict before, and
    # tasks.py calls it strict directly)
    src = open(os.path.join(ROOT, path)).read()
    lambdas = set(_lambda_calls(path))
    new = ("set_stop_broker_order_id", "set_trail_params", "mark_profit_target_taken")
    direct = [m.start() for m in re.finditer(r"(?<!lambda: )db\.(" + "|".join(new) + r")\(", src)]
    for pos in direct:
        depth, i = 1, src.index("(", pos) + 1
        while depth:
            depth += {"(": 1, ")": -1}.get(src[i], 0)
            i += 1
        text = src[pos:i]
        if any(text in lam for lam in lambdas):
            continue
        assert "strict=True" not in text


# ── one call site per file, the real writers failing at the UPDATE ───────

def _recording():
    """execution._record_placed_stop, with its return values kept."""
    real = execution._record_placed_stop
    returns = []

    def rec(*a, **k):
        returns.append(real(*a, **k))
        return returns[-1]
    return rec, returns


def test_failed_sell_restore_with_a_failing_update_alerts_once_and_places_nothing_else():
    client = MagicMock()
    client.get_open_position.return_value = MagicMock(qty=3)
    rec, returns = _recording()
    with patch("db._get_conn", side_effect=lambda: _failing_conn()), patch("db._put_conn"), \
         patch("db.get_position_stop", return_value={"stop_price": 90.0}), \
         patch("ibkr.get_client", return_value=client), \
         patch("ibkr.get_open_orders", return_value=[]), \
         patch("execution._record_placed_stop", new=rec), \
         patch("tasks.manage_stop_place", return_value={"order_id": 5}) as place, \
         patch("tasks.manage_cancel_stop_orders_for") as cancel, \
         patch("tasks._queue_reprotect") as queue, patch("tasks.open_manual_action") as manual, \
         patch("alerts._send") as send:
        execution._restore_stop_after_failed_sell("NVDA")
    assert returns == [False]
    place.assert_called_once_with("NVDA", 3.0, 90.0)
    cancel.assert_not_called()
    queue.assert_not_called()
    manual.assert_not_called()
    assert _sent(send, "STOP RECORD NOT UPDATED") == 1
    assert _sent(send, "UNPROTECTED") == 0


def test_breakeven_with_failing_updates_alerts_once_and_places_nothing_else():
    rm = object.__new__(risk_manager.RiskManager)
    rec, returns = _recording()
    with patch("db._get_conn", side_effect=lambda: _failing_conn()), patch("db._put_conn"), \
         patch("db.get_position_stop", return_value={"stop_price": 90.0}), \
         patch("tasks._resting_sell_stops", return_value=[]), \
         patch("execution._record_placed_stop", new=rec), \
         patch("tasks.manage_cancel_stop_orders_for") as cancel, \
         patch("tasks.manage_stop_place", return_value={"order_id": 5}) as place, \
         patch("tasks._queue_reprotect") as queue, \
         patch("alerts._send") as send:
        assert rm._breakeven_without_sale("NVDA", 1, 100.0) is True
    assert returns == [False]
    cancel.assert_called_once_with("NVDA")
    place.assert_called_once()
    queue.assert_not_called()
    assert _sent(send, "STOP RECORD NOT UPDATED") == 1
    # both writes are tried and both named in the one alert
    text = next(c[0][0] for c in send.call_args_list if "STOP RECORD NOT UPDATED" in c[0][0])
    assert "order id: UpdateFailed" in text
    assert "profit target taken: UpdateFailed" in text
    assert _sent(send, "UNPROTECTED") == 0


def test_without_strict_the_same_failure_was_silent():
    # the defect: a non-strict writer inside the writes list reads as success
    with patch("db._get_conn", side_effect=lambda: _failing_conn()), patch("db._put_conn"), \
         patch("alerts._send") as send:
        ok = execution._record_placed_stop("NVDA", "test", 5,
                                           [("order id", lambda: db.set_stop_broker_order_id("NVDA", 5))])
    assert ok is True
    assert _sent(send, "STOP RECORD NOT UPDATED") == 0


def test_failed_trail_restore_with_failing_updates_alerts_once_and_places_nothing_else():
    # record 85, a resting STP at 87, the TRAIL fails: the restore goes back
    # at 87 and both its record writes (order id, record stop) fail at the
    # UPDATE. Before, the record-stop write sat outside the list and only
    # logged a warning.
    current = 95.0
    client = MagicMock()
    client.get_all_positions.return_value = [MagicMock(symbol="NVDA", qty=7, current_price=current)]
    rm = object.__new__(risk_manager.RiskManager)
    rm._client = client
    rec_row = {"ticker": "NVDA", "stop_price": 85.0, "thesis_bucket": "Accelerator",
               "entry_price": round(current / 1.26, 2), "trailing_active": False,
               "trailing_high": 99.0}
    resting = [{"ticker": "NVDA", "action": "SELL", "order_type": "STP", "qty": 7.0,
                "stop_price": 87.0, "status": "Submitted"}]
    reads = []

    def read(ticker, *a, **k):
        reads.append(ticker)
        return list(resting) if len(reads) == 1 else []
    broker = MagicMock()
    broker.trail.side_effect = RuntimeError("broker")
    broker.place.return_value = {"order_id": 3}
    rec, returns = _recording()
    with patch("db._get_conn", side_effect=lambda: _failing_conn()), patch("db._put_conn"), \
         patch("db.get_all_position_stops", return_value=[rec_row]), \
         patch("db.get_position_stop", return_value=rec_row), \
         patch("risk_manager.SETUP_GATES_ENABLED", False), \
         patch.object(risk_manager.RiskManager, "get_atr", return_value=4.0), \
         patch("tasks._resting_sell_stops", side_effect=read), \
         patch("tasks.manage_cancel_stop_orders_for", new=broker.cancel), \
         patch("tasks.manage_place_trailing_stop", new=broker.trail), \
         patch("tasks.manage_stop_place", new=broker.place), \
         patch("tasks._reconcile_alert_due", return_value=True), \
         patch("execution._record_placed_stop", new=rec), \
         patch("tasks._queue_reprotect") as queue, patch("tasks.open_manual_action") as manual, \
         patch("alerts._send") as send:
        alerts = rm.check_trailing_stops()
    assert returns == [False]
    assert broker.mock_calls[0] == call.cancel("NVDA")
    broker.cancel.assert_called_once_with("NVDA")
    broker.trail.assert_called_once()
    broker.place.assert_called_once_with("NVDA", 7.0, 87.0, market_price=95.0)
    queue.assert_not_called()
    manual.assert_not_called()
    assert not [a for a in alerts if a["action"] == "FIX_STOP"]
    assert _sent(send, "STOP RECORD NOT UPDATED") == 1
    text = next(c[0][0] for c in send.call_args_list if "STOP RECORD NOT UPDATED" in c[0][0])
    assert "order id: UpdateFailed" in text
    assert "record stop: UpdateFailed" in text
