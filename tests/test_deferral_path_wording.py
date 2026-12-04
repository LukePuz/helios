"""Market-closed deferral wording (limitations audit 2026-12-03 17:23 #1,
roadmap 04gs): the alert and log line say which path the approval will take
at the open. Older than tasks.DEFERRED_ENTRY_MAX_AGE_HOURS by then, it is
expired and re-analysed (or expired only, with STALE_ENTRY_EXPIRE_ONLY), not
retried with a drift check. Wording only; nothing decides on it."""
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import execution
import tasks

ETA = datetime(2026, 12, 4, 14, 30, tzinfo=timezone.utc)      # 09:30 ET


def _appr(hours_before_eta):
    return {"id": 179, "ticker": "AMZN", "timestamp": ETA - timedelta(hours=hours_before_eta)}


def test_cap_is_16h():
    assert tasks.DEFERRED_ENTRY_MAX_AGE_HOURS == 16
    assert execution.tasks_cap_hours() == 16


def test_an_after_close_approval_is_reanalysed():
    path, age = execution._deferral_path(_appr(17.3), ETA)       # 16:10 ET the day before
    assert path == "reanalyse"
    assert round(age, 1) == 17.3


def test_an_evening_approval_is_retried():
    path, age = execution._deferral_path(_appr(13.5), ETA)       # 20:00 ET
    assert path == "retry"


def test_expire_only_switch():
    with patch("config.STALE_ENTRY_EXPIRE_ONLY", True):
        assert execution._deferral_path(_appr(17.3), ETA)[0] == "expire_only"


def test_naive_timestamp_is_utc():
    a = {"timestamp": (ETA - timedelta(hours=17)).replace(tzinfo=None)}
    assert execution._deferral_path(a, ETA)[0] == "reanalyse"


def test_unknown_when_no_timestamp():
    assert execution._deferral_path({"ticker": "AMZN"}, ETA) == (None, None)
    assert execution._deferral_path(_appr(17), "not a datetime") == (None, None)


def _mhfc():
    import importlib.util
    import os
    spec = importlib.util.spec_from_file_location(
        "mhfc_for_wording", os.path.join(os.path.dirname(__file__), "test_market_hours_fail_closed.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_end_to_end_an_old_approval_alert_says_reanalysed_and_scheduling_is_unchanged():
    mod = _mhfc()
    base = mod._approval

    def aged(action="ADD", shares_initial=10):
        a = base(action, shares_initial)
        a["timestamp"] = mod.ETA - timedelta(hours=17.3)
        return a
    mod._approval = aged
    result, m = mod._run()
    assert result is False
    assert execution.last_outcome_reason() == "deferred: market closed, retry scheduled for the open"
    m["retry"].apply_async.assert_called_once_with(args=[7], eta=mod.ETA, queue="ops")
    m["order"].assert_not_called()
    text = m["send"].call_args[0][0]
    assert "it will be 17.3h old, past the 16h limit, so it will be expired and the ticker " \
           "re-analysed from scratch instead of filled." in text
    assert "price/drift check" not in text


def test_end_to_end_a_young_approval_keeps_the_retry_wording():
    mod = _mhfc()
    base = mod._approval

    def young(action="ADD", shares_initial=10):
        a = base(action, shares_initial)
        a["timestamp"] = mod.ETA - timedelta(hours=13.5)
        return a
    mod._approval = young
    result, m = mod._run()
    m["retry"].apply_async.assert_called_once_with(args=[7], eta=mod.ETA, queue="ops")
    assert "with a fresh price/drift check." in m["send"].call_args[0][0]
