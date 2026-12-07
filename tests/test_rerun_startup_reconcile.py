"""A startup reconcile skipped for a closed broker port runs once the
gateway is back, before 09:25 ET the same day (audit 2026-12-06 03:23 #4)."""
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

import tasks

SKIPPED = "2026-12-07T10:01:00+00:00"            # 05:01 ET Mon
AT_0700 = datetime(2026, 12, 7, 12, 0, tzinfo=timezone.utc)
AT_0926 = datetime(2026, 12, 7, 14, 26, tzinfo=timezone.utc)
NEXT_DAY = datetime(2026, 12, 8, 11, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _broker_reads_and_claim():
    """Reads answer and the claim is won unless a test says otherwise."""
    r = MagicMock()
    r.set.return_value = True
    with patch("ibkr.get_client"), patch("ibkr.get_open_orders", return_value=[]), \
         patch("ibkr.get_fresh_stock_positions", return_value={}), \
         patch("stop_lock._redis", return_value=r):
        yield r


def _state(skipped=SKIPPED, done=None):
    return lambda k: {"startup_reconcile_skipped_at": skipped,
                      "startup_reconcile_rerun_at": done}.get(k)


def test_due_only_when_skipped_and_not_rerun_today_before_the_cut():
    with patch("db.get_state", side_effect=_state()), patch("db.set_state") as st:
        assert tasks._startup_reconcile_rerun_due(AT_0700) == SKIPPED
        st.assert_not_called()
    with patch("db.get_state", side_effect=_state(skipped=None)):
        assert tasks._startup_reconcile_rerun_due(AT_0700) is None
    with patch("db.get_state", side_effect=_state(done="2026-12-07T11:00:00+00:00")):
        assert tasks._startup_reconcile_rerun_due(AT_0700) is None
    with patch("db.get_state", side_effect=_state()), patch("db.set_state") as st:
        assert tasks._startup_reconcile_rerun_due(NEXT_DAY) is None
        st.assert_not_called()


def test_after_the_cut_marks_done_and_alerts_once():
    with patch("db.get_state", side_effect=_state()), patch("db.set_state") as st, \
         patch("alerts._send") as send:
        assert tasks._startup_reconcile_rerun_due(AT_0926) is None
    st.assert_called_once()
    assert st.call_args.args[0] == "startup_reconcile_rerun_at"
    assert "still not run" in send.call_args.args[0]


def test_due_never_raises():
    with patch("db.get_state", side_effect=RuntimeError("db")):
        assert tasks._startup_reconcile_rerun_due(AT_0700) is None


def test_task_runs_once_the_port_is_open_and_claims_first():
    import main
    order = []
    with patch("tasks._startup_reconcile_rerun_due", return_value=SKIPPED), \
         patch.object(main, "_broker_port_open", return_value=True), \
         patch("db.set_state", side_effect=lambda *a: order.append(a[0])), \
         patch.object(main, "_startup_reconcile", side_effect=lambda: order.append("reconcile")), \
         patch("alerts._send") as send:
        tasks.rerun_startup_reconcile.run()
    assert order == ["startup_reconcile_rerun_at", "reconcile"]
    assert "Startup reconciliation run" in send.call_args.args[0]


def test_task_waits_while_the_port_is_closed_or_not_due():
    import main
    with patch("tasks._startup_reconcile_rerun_due", return_value=SKIPPED), \
         patch.object(main, "_broker_port_open", return_value=False), \
         patch("db.set_state") as st, patch.object(main, "_startup_reconcile") as rec:
        tasks.rerun_startup_reconcile.run()
    st.assert_not_called()
    rec.assert_not_called()
    with patch("tasks._startup_reconcile_rerun_due", return_value=None), \
         patch.object(main, "_broker_port_open") as port:
        tasks.rerun_startup_reconcile.run()
    port.assert_not_called()


def test_task_never_raises_out_of_the_reconcile():
    import main
    with patch("tasks._startup_reconcile_rerun_due", return_value=SKIPPED), \
         patch.object(main, "_broker_port_open", return_value=True), \
         patch("db.set_state"), \
         patch.object(main, "_startup_reconcile", side_effect=RuntimeError("ib")), \
         patch("alerts._send") as send:
        tasks.rerun_startup_reconcile.run()
    send.assert_not_called()


def test_beat_entry():
    e = tasks.app.conf.beat_schedule["rerun-startup-reconcile"]
    assert e["task"] == "tasks.rerun_startup_reconcile"
    assert e["options"]["queue"] == "ops" and e["options"]["expires"] == 240


def test_failed_reads_leave_it_unclaimed():
    import main
    with patch("tasks._startup_reconcile_rerun_due", return_value=SKIPPED), \
         patch.object(main, "_broker_port_open", return_value=True), \
         patch("ibkr.get_open_orders", side_effect=ConnectionError("not synced")), \
         patch("db.set_state") as st, patch.object(main, "_startup_reconcile") as rec:
        tasks.rerun_startup_reconcile.run()
    st.assert_not_called()
    rec.assert_not_called()


def test_lost_or_failed_claim_does_not_run(_broker_reads_and_claim):
    import main
    for claim in ({"return_value": None}, {"side_effect": RuntimeError("redis")}):
        _broker_reads_and_claim.set.reset_mock(return_value=True, side_effect=True)
        _broker_reads_and_claim.set.configure_mock(**claim)
        with patch("tasks._startup_reconcile_rerun_due", return_value=SKIPPED), \
             patch.object(main, "_broker_port_open", return_value=True), \
             patch("db.set_state") as st, patch.object(main, "_startup_reconcile") as rec:
            tasks.rerun_startup_reconcile.run()
        st.assert_not_called()
        rec.assert_not_called()
    key = _broker_reads_and_claim.set.call_args.args[0]
    assert key == f"helios:rerun_startup_reconcile:{SKIPPED}"


def test_unsynced_cache_leaves_it_unclaimed():
    import main
    pos = MagicMock()
    pos.symbol = "NVDA"
    with patch("tasks._startup_reconcile_rerun_due", return_value=SKIPPED), \
         patch.object(main, "_broker_port_open", return_value=True), \
         patch("ibkr.get_fresh_stock_positions", return_value={"NVDA": 1.0, "ANET": 2.0}), \
         patch("ibkr.get_client") as client, \
         patch("db.set_state") as st, patch.object(main, "_startup_reconcile") as rec:
        client.return_value.get_all_positions.return_value = [pos]
        tasks.rerun_startup_reconcile.run()
    st.assert_not_called()
    rec.assert_not_called()
    with patch("tasks._startup_reconcile_rerun_due", return_value=SKIPPED), \
         patch.object(main, "_broker_port_open", return_value=True), \
         patch("ibkr.get_fresh_stock_positions", return_value={"NVDA": 1.0}), \
         patch("ibkr.get_client") as client, \
         patch("db.set_state"), patch.object(main, "_startup_reconcile") as rec, \
         patch("alerts._send"):
        client.return_value.get_all_positions.return_value = [pos]
        tasks.rerun_startup_reconcile.run()
    rec.assert_called_once()
