"""deploy/watchdog.py defers its gateway port alert to deploy/gateway_nag.py
while the pager has paged recently (no double paging). No network."""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "deploy"))
import watchdog  # noqa: E402

NOW = datetime(2026, 12, 13, 8, 0, tzinfo=timezone.utc)


def _state(tmp_path, **kw):
    p = tmp_path / "gateway_nag.json"
    p.write_text(json.dumps(kw))
    return p


def test_fresh_page_means_active(tmp_path):
    p = _state(tmp_path, last_page=(NOW - timedelta(minutes=2)).isoformat(), pages=3)
    assert watchdog._gateway_pager_active(NOW, p) is True


def test_stale_missing_or_bad_means_inactive(tmp_path):
    assert watchdog._gateway_pager_active(NOW, _state(
        tmp_path, last_page=(NOW - timedelta(minutes=6)).isoformat())) is False
    assert watchdog._gateway_pager_active(NOW, _state(tmp_path)) is False
    assert watchdog._gateway_pager_active(NOW, tmp_path / "absent.json") is False
    bad = tmp_path / "bad.json"
    bad.write_text("{x")
    assert watchdog._gateway_pager_active(NOW, bad) is False


def _run_gateway_only(active, chat=()):
    with patch.object(sys, "argv", ["watchdog.py", "--gateway-only"]), \
         patch("watchdog._send_boot_notice"), \
         patch("watchdog._check_gateway_login", return_value=["port 7496 is NOT listening"]), \
         patch("watchdog._check_chat_listener", return_value=list(chat)), \
         patch("watchdog._gateway_pager_active", return_value=active), \
         patch("watchdog._clear_alert_state") as clear, \
         patch("watchdog._say") as say, \
         patch("watchdog._emit") as emit:
        watchdog.main()
    return emit, clear, say


def test_gateway_only_defers_to_an_active_pager_without_logging_ok():
    emit, clear, say = _run_gateway_only(True)
    emit.assert_not_called()
    clear.assert_called_once_with("watchdog_gateway_alert_at")
    assert not [c for c in say.call_args_list if c.args == ("OK",)]
    assert any("left to deploy/gateway_nag.py" in c.args[0] for c in say.call_args_list)


def test_deferral_still_alerts_other_problems():
    emit, _, _ = _run_gateway_only(True, chat=["chat listener down"])
    assert emit.call_args.args[0] == ["chat listener down"]


def test_gateway_only_alerts_as_before_without_the_pager():
    emit, _, _ = _run_gateway_only(False)
    assert emit.call_args.args[0] == ["port 7496 is NOT listening"]
