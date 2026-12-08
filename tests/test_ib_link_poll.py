"""IBKR link poll (audit 2026-12-07 21:23 #2): stamps buffered link codes
every 30 s in regular hours. No IBKR, no DB."""
from unittest.mock import MagicMock, patch

import pytest

import ibkr
import tasks


@pytest.fixture(autouse=True)
def _no_backoff_left(monkeypatch):
    monkeypatch.setattr(tasks, "_ib_link_poll_skip_until", 0.0)
    monkeypatch.setattr(tasks, "_ib_link_poll_failing", False)


def test_poll_runs_the_loop_once_and_reports_connected():
    ib = MagicMock()
    ib.isConnected.return_value = True
    with patch("ibkr.get_ib", return_value=ib) as g:
        assert ibkr.poll_ib_link() == {"connected": True, "error": None}
    g.assert_called_once_with(max_attempts=1)
    ib.sleep.assert_called_once_with(0.2)
    ib.placeOrder.assert_not_called()


def test_poll_never_raises_on_a_failed_connect():
    with patch("ibkr.get_ib", side_effect=ConnectionError("refused")):
        out = ibkr.poll_ib_link()
    assert out["connected"] is False and out["error"].startswith("ConnectionError")


def test_buffered_codes_reach_the_shared_key_during_the_settle():
    """The settle runs the event loop; a queued 1100 reaches _on_ib_error."""
    seen = []
    ib = MagicMock()
    ib.sleep.side_effect = lambda s: ibkr._on_ib_error(-1, 1100, "Connectivity lost", None)
    with patch("ibkr.get_ib", return_value=ib), \
         patch("ibkr._record_ib_link", side_effect=seen.append):
        ibkr.poll_ib_link()
    assert seen == [1100]


@pytest.mark.switches(IB_LINK_POLL_ENABLED=True)
def test_task_polls_in_market_hours_only():
    with patch("market_data.is_market_hours", return_value=False), \
         patch("ibkr.poll_ib_link") as p:
        tasks.ib_link_poll()
    p.assert_not_called()
    with patch("market_data.is_market_hours", return_value=True), \
         patch("ibkr.poll_ib_link", return_value={"connected": True, "error": None}) as p:
        tasks.ib_link_poll()
    p.assert_called_once()


@pytest.mark.switches(IB_LINK_POLL_ENABLED=False)
def test_task_off_does_nothing():
    with patch("market_data.is_market_hours", return_value=True), \
         patch("ibkr.poll_ib_link") as p:
        tasks.ib_link_poll()
    p.assert_not_called()


@pytest.mark.switches(IB_LINK_POLL_ENABLED=True)
def test_task_never_raises():
    with patch("market_data.is_market_hours", side_effect=RuntimeError("x")):
        tasks.ib_link_poll()


def test_beat_entry_is_on_ops_every_30_s_and_expires_before_the_next():
    e = tasks.app.conf.beat_schedule["ib-link-poll"]
    assert e["task"] == "tasks.ib_link_poll" and e["schedule"] == 30
    assert e["options"] == {"queue": "ops", "expires": 25}


@pytest.mark.switches(IB_LINK_POLL_ENABLED=True)
def test_task_logs_only_the_change_when_tws_is_down(monkeypatch, caplog):
    import logging
    monkeypatch.setattr(tasks, "_ib_link_poll_failing", False)
    monkeypatch.setattr(tasks, "_IB_LINK_POLL_BACKOFF_S", 0.0)
    caplog.set_level(logging.INFO)
    bad = {"connected": False, "error": "ConnectionRefusedError: x"}
    good = {"connected": True, "error": None}
    with patch("market_data.is_market_hours", return_value=True):
        for r in (bad, bad, bad, good, good):
            with patch("ibkr.poll_ib_link", return_value=r):
                tasks.ib_link_poll()
    msgs = [r.getMessage() for r in caplog.records if "ib_link_poll" in r.getMessage()]
    assert len(msgs) == 2 and "connect failing" in msgs[0] and "recovered" in msgs[1]


@pytest.mark.switches(IB_LINK_POLL_ENABLED=True)
def test_a_failed_connect_backs_off_60_s_then_polls_again():
    """Audit 2026-12-07 23:23 #7."""
    bad = {"connected": False, "error": "ConnectionRefusedError: x"}
    good = {"connected": True, "error": None}
    clock = [1000.0]
    with patch("market_data.is_market_hours", return_value=True), \
         patch("time.monotonic", side_effect=lambda: clock[0]), \
         patch("ibkr.poll_ib_link", side_effect=[bad, good, good]) as p:
        tasks.ib_link_poll()            # fails at 1000: skip until 1060
        clock[0] = 1030.0
        tasks.ib_link_poll()            # skipped
        assert p.call_count == 1
        clock[0] = 1061.0
        tasks.ib_link_poll()            # polls, succeeds: no back-off
        clock[0] = 1091.0
        tasks.ib_link_poll()
    assert p.call_count == 3
