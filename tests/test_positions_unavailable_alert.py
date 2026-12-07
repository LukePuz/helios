"""One throttled alert for every analysis dropped on an unreadable broker
positions read (audits 2026-12-06 05:23 #1a, 07:23 #1b and nit)."""
from unittest.mock import MagicMock, patch

from agents import crew


def _alert(sent):
    with patch("tasks._reconcile_alert_due", return_value=True) as due, \
         patch("tasks._reconcile_alert_retry_soon") as soon, \
         patch("alerts._send", return_value=sent) as send:
        crew._positions_unavailable_alert("held position review", "portfolio")
    return due, soon, send


def test_sent_alert_keeps_the_window():
    due, soon, send = _alert(123)
    due.assert_called_once_with("analysis_positions_unavailable")
    assert "held position review" in send.call_args.args[0]
    soon.assert_not_called()


def test_failed_send_rearms_soon():
    due, soon, send = _alert(None)
    soon.assert_called_once_with("analysis_positions_unavailable")


def test_never_raises():
    with patch("tasks._reconcile_alert_due", side_effect=RuntimeError("db")):
        crew._positions_unavailable_alert("x", "NVDA")
    with patch("tasks._reconcile_alert_due", return_value=True), \
         patch("tasks._reconcile_alert_retry_soon", side_effect=RuntimeError("db")), \
         patch("alerts._send", return_value=None):
        crew._positions_unavailable_alert("x", "NVDA")


def test_held_review_red_flag_and_plan_level_drops_alert():
    with patch("ibkr.IBKRClient", return_value=MagicMock()), \
         patch("agents.crew._get_positions", return_value=None), \
         patch("agents.crew.log_review_skipped"), \
         patch("agents.red_flag.release"), \
         patch("agents.crew._positions_unavailable_alert") as alert:
        assert crew.review_all_held_positions() == []
        assert crew.review_red_flag("NVDA", "late_filing", "Nvidia delays 10-Q") is None
        assert crew.review_plan_level("NVDA", "stop", 90.0, price=91.0) is None
    whats = [c.args[0] for c in alert.call_args_list]
    assert whats == ["held position review", "red-flag review", "plan-level review"]


def test_plan_level_not_held_does_not_alert():
    with patch("ibkr.IBKRClient", return_value=MagicMock()), \
         patch("agents.crew._get_positions", return_value={"AMD": {}}), \
         patch("agents.crew._positions_unavailable_alert") as alert:
        assert crew.review_plan_level("NVDA", "stop", 90.0, price=91.0) is None
    alert.assert_not_called()
