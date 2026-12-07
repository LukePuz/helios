"""Startup reconciliation waits for the orders worker (audit 00:53 A0053-3)."""
from unittest.mock import MagicMock, patch

import main


def test_reconcile_runs_once_the_orders_worker_answers():
    with patch("main._orders_worker_ready", return_value=True), \
         patch("main._broker_port_open", return_value=True), \
         patch("main._reconcile_positions") as pos, \
         patch("main._reconcile_open_orders") as orders:
        main._startup_reconcile()
    pos.assert_called_once()
    orders.assert_called_once()


def test_reconcile_skipped_with_alert_when_worker_never_answers():
    with patch("main._orders_worker_ready", return_value=False), \
         patch("main._reconcile_positions") as pos, \
         patch("main._reconcile_open_orders") as orders, \
         patch("alerts._send") as send:
        main._startup_reconcile()
    pos.assert_not_called()
    orders.assert_not_called()
    assert "skipped" in send.call_args[0][0]


def test_stale_market_buy_cancel_names_the_order_fully():
    # orderIds repeat across clientIds: the cancel carries ticker and permId
    orders = [{"order_id": 5, "perm_id": 777, "ticker": "AMD", "action": "BUY",
               "order_type": "MKT", "qty": 10},
              {"order_id": 6, "ticker": "NVDA", "action": "BUY", "order_type": "MKT", "qty": 3},
              {"order_id": 7, "ticker": "AMD", "action": "SELL", "order_type": "STP", "qty": 10}]
    with patch("ibkr.get_client"), patch("ibkr.get_open_orders", return_value=orders), \
         patch("tasks.manage_cancel_order", return_value=True) as cancel, \
         patch("alerts._send"):
        main._reconcile_open_orders()
    assert [c.args + tuple(sorted(c.kwargs.items())) for c in cancel.call_args_list] == [
        (5, ("perm_id", 777), ("symbol", "AMD")), (6, ("perm_id", None), ("symbol", "NVDA"))]


def test_ready_polls_until_a_ping_answers():
    replies = iter([[], [{"orders@h": {"ok": "pong"}}]])
    with patch("tasks.app.control.ping", side_effect=lambda **k: next(replies)), \
         patch("main.time.sleep"):
        assert main._orders_worker_ready(wait_s=60) is True


def test_orders_worker_starts_before_reconcile_and_the_rest_after():
    """A0253-5: beat and the other workers must not race the startup pass."""
    import threading
    calls = []
    services = {"celery_beat": {"label": "beat"}, "celery_orders_worker": {"label": "orders"},
                "celery_worker": {"label": "ops"}}
    started = threading.Event()

    def fake_thread(target, **k):
        class T:
            def start(self):
                target(); started.set()
        return T()

    with patch("process_manager.SERVICES", services), \
         patch("process_manager.start", side_effect=lambda n: calls.append(n) or "ok"), \
         patch("main._bounded_startup_reconcile", side_effect=lambda: calls.append("reconcile")), \
         patch("main.time.sleep"), patch("main.threading.Thread", fake_thread):
        main._auto_start_services()
    assert calls[:2] == ["celery_orders_worker", "reconcile"]
    assert set(calls[2:]) == {"celery_beat", "celery_worker"}


def _adopt(record=None, resting=(), last=200.0):
    from unittest.mock import MagicMock
    client = MagicMock()
    client.get_open_position.return_value = MagicMock(avg_entry_price=100.0)
    rm = MagicMock()
    rm.calculate_stop.return_value = (90.0, "ATR")
    place = MagicMock(return_value={"order_id": 7})
    with patch("db.get_position_stop", return_value=record), \
         patch("ibkr.get_latest_price", return_value=last), \
         patch("db.upsert_position_stop") as upsert, patch("db.set_stop_broker_order_id"):
        msg = main._adopt_position(client, rm, "AMD", 10.0, place, lambda t: list(resting))
    return msg, place, upsert


def test_adoption_skips_a_position_recorded_meanwhile():
    msg, place, upsert = _adopt(record={"stop_price": 95.0})
    assert msg is None
    place.assert_not_called(); upsert.assert_not_called()


def test_adoption_stops_only_the_uncovered_shares():
    msg, place, _ = _adopt(resting=[{"qty": 4.0}])
    place.assert_called_once_with("AMD", 6.0, 90.0, market_price=200.0)
    msg, place, upsert = _adopt(resting=[{"qty": 4.0, "stop_price": 95.0}])
    place.assert_called_once_with("AMD", 6.0, 95.0, market_price=200.0)  # A0453-5: the resting level
    assert upsert.call_args.kwargs["stop_price"] == 95.0
    msg, place, upsert = _adopt(resting=[{"qty": 10.0}])
    place.assert_not_called(); upsert.assert_called_once()


def test_short_is_not_adopted():
    from unittest.mock import MagicMock
    place = MagicMock()
    with patch("db.get_position_stop", return_value=None), patch("db.upsert_position_stop") as up:
        msg = main._adopt_position(MagicMock(), MagicMock(), "AMD", -5.0, place, lambda t: [])
    place.assert_not_called(); up.assert_not_called()
    assert "SHORT" in msg


def test_hung_reconcile_does_not_block_the_rest():
    """A0453-1: a hang releases the startup after the limit, with an alert."""
    import threading
    gate = threading.Event()
    with patch("main._startup_reconcile", side_effect=lambda: gate.wait(5)), \
         patch("alerts._send") as send:
        main._bounded_startup_reconcile(limit_s=0.05)
    gate.set()
    assert "slow" in send.call_args[0][0]


def test_adoption_places_nothing_at_or_above_the_last_price():
    """Professor M72: an underwater adopted position would sell at the open."""
    for last in (85.0, None):
        msg, place, upsert = _adopt(last=last)
        place.assert_not_called(); upsert.assert_called_once()
        assert "nothing placed" in msg


def test_overrun_reconcile_reports_how_it_ended():
    """A0653-7: after the 'slow' alert, a second alert says it finished."""
    import time as _t
    with patch("main._startup_reconcile", side_effect=lambda: _t.sleep(0.15)), \
         patch("alerts._send") as send:
        main._bounded_startup_reconcile(limit_s=0.05)
        _t.sleep(0.3)
    texts = [c[0][0] for c in send.call_args_list]
    assert any("slow" in x for x in texts) and any("finished after" in x for x in texts)


def test_overrun_reconcile_failure_is_sent_as_a_critical_alert():
    import time as _t
    import alert_policy

    def boom():
        _t.sleep(0.15)
        raise RuntimeError("broker hung")
    with patch("main._startup_reconcile", side_effect=boom), patch("alerts._send") as send:
        main._bounded_startup_reconcile(limit_s=0.05)
        _t.sleep(0.3)
    failed = [c[0][0] for c in send.call_args_list if "FAILED" in c[0][0]]
    assert failed and failed[0].startswith("⚠️ <b>Startup reconciliation FAILED</b>")
    assert "broker hung" in failed[0]
    assert alert_policy.classify(failed[0])[0] == alert_policy.CRITICAL
    ok = "ℹ️ <b>Startup reconciliation</b> finished after 412s."
    assert alert_policy.classify(ok) == (alert_policy.LOW, "startup_info")
    old_failure = "ℹ️ <b>Startup reconciliation</b> failed after 412s: broker hung."
    assert alert_policy.classify(old_failure)[0] == alert_policy.CRITICAL


def test_reconcile_skipped_with_alert_when_broker_port_closed():
    with patch("main._orders_worker_ready", return_value=True), \
         patch("main._broker_port_open", return_value=False), \
         patch("main._reconcile_positions") as pos, \
         patch("main._reconcile_open_orders") as orders, \
         patch("db.set_state") as state, \
         patch("alerts._send") as send:
        main._startup_reconcile()
    pos.assert_not_called()
    orders.assert_not_called()
    assert state.call_args.args[0] == "startup_reconcile_skipped_at"
    (text,) = [c.args[0] for c in send.call_args_list]
    assert "IBKR unreachable" in text and "restart helios-local" in text


def test_broker_port_probe_is_closed_on_error():
    with patch("socket.create_connection", side_effect=OSError("refused")) as conn, \
         patch("main.time.sleep") as nap:
        assert main._broker_port_open() is False
    assert conn.call_count == 3 and nap.call_count == 2
    with patch("socket.create_connection", side_effect=[OSError("restarting"), MagicMock()]), \
         patch("main.time.sleep"):
        assert main._broker_port_open() is True
    with patch("socket.create_connection") as conn:
        assert main._broker_port_open() is True
    conn.assert_called_once()


def test_a_pass_that_reaches_the_broker_marks_any_skip_done():
    with patch("main._orders_worker_ready", return_value=True), \
         patch("main._broker_port_open", return_value=True), \
         patch("main._reconcile_positions"), patch("main._reconcile_open_orders"), \
         patch("db.set_state") as state:
        main._startup_reconcile()
    assert state.call_args_list[0].args[0] == "startup_reconcile_rerun_at"
