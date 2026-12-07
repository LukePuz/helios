"""A declined self-heal is throttled like an alert; a real heal always goes
out (limitations audit 2026-12-06 03:23 #2)."""
from unittest.mock import patch

from deploy import watchdog


def _main(monkeypatch, tmp_path, heal_notes, due=True, send_ok=True):
    monkeypatch.setattr(watchdog, "_PLANNED_RESTART_MARKER", tmp_path / ".planned_restart")
    monkeypatch.setattr(watchdog.sys, "argv", ["watchdog.py", "--heal"])
    with patch.object(watchdog, "_service_state", return_value="failed"), \
         patch.object(watchdog, "_check_processes", return_value=[]), \
         patch.object(watchdog, "_check_snapshot_freshness", return_value=[]), \
         patch.object(watchdog, "_ping_orders_worker", return_value=None), \
         patch.object(watchdog, "_orders_active_tasks", return_value=None), \
         patch.object(watchdog, "_attempt_heal", return_value=heal_notes), \
         patch.object(watchdog, "_emit"), \
         patch.object(watchdog, "_alert_due", return_value=due) as alert_due, \
         patch.object(watchdog, "_clear_alert_state") as clear, \
         patch.object(watchdog, "_send_telegram", return_value=send_ok) as send:
        watchdog.main()
    return alert_due, clear, send


def test_a_real_heal_always_sends(monkeypatch, tmp_path):
    alert_due, clear, send = _main(monkeypatch, tmp_path, ["🔧 Self-heal triggered (x) — restart 1/4 in 24h"])
    send.assert_called_once()
    assert not any(c.args and c.args[0] == "watchdog_heal_declined_at" for c in alert_due.call_args_list)


def test_a_decline_is_throttled(monkeypatch, tmp_path):
    notes = ["⛔️ Self-heal declined: 4 restarts in the last 24h"]
    alert_due, clear, send = _main(monkeypatch, tmp_path, notes, due=False)
    send.assert_not_called()
    assert alert_due.call_args.args[0] == "watchdog_heal_declined_at"
    alert_due, clear, send = _main(monkeypatch, tmp_path, notes, due=True)
    send.assert_called_once()


def test_a_failed_send_gives_the_throttle_back(monkeypatch, tmp_path):
    notes = ["⛔️ Self-heal declined: 4 restarts in the last 24h"]
    alert_due, clear, send = _main(monkeypatch, tmp_path, notes, due=True, send_ok=False)
    clear.assert_any_call("watchdog_heal_declined_at")


def test_wait_for_ibkr_caps_below_the_installed_start_timeout():
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "deploy/systemd/wait-for-ibkr.sh").read_text()
    assert 'WAIT_MAX_S="${WAIT_FOR_IBKR_MAX:-75}"' in src
    assert 'TIMEOUT_S="$WAIT_MAX_S"' in src
