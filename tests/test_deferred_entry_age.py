"""Deferred entries older than 16 h are re-analysed, not executed (2026-10-27,
limitations audit finding 13)."""
import pytest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import tasks


@pytest.fixture(autouse=True)
def _claim_wins():
    """retry_deferred_entry claims the row before executing (FAILED -> PROCESSING)."""
    with patch("db.claim_deferred_entry_for_retry", return_value=True):
        yield



def _approval(hours_old):
    return {"id": 7, "ticker": "SNOW", "action": "OPEN", "status": "FAILED",
            "timestamp": datetime.now(timezone.utc) - timedelta(hours=hours_old)}


def test_stale_approval_is_expired_and_reanalysed():
    with patch("db.get_approval_by_id", return_value=_approval(60)), \
         patch("db.expire_failed_entry", return_value=True) as expire, \
         patch("execution.execute_approved") as execute, \
         patch("tasks.deep_analyze_event.apply_async") as analyse:
        tasks.retry_deferred_entry.run(7)
    execute.assert_not_called()
    assert expire.call_args.args[0] == 7 and "60h old" in expire.call_args.args[1]
    event = analyse.call_args.kwargs["args"][0]
    assert event["ticker"] == "SNOW" and event["source"] == "stale_entry_recheck"


def test_duplicate_delivery_of_a_stale_retry_queues_one_reanalysis():
    """Several queued copies read FAILED; only the copy that expires the row re-analyses."""
    outcomes = iter([True, False, False])
    with patch("db.get_approval_by_id", return_value=_approval(60)), \
         patch("db.expire_failed_entry", side_effect=lambda *a: next(outcomes)), \
         patch("execution.execute_approved") as execute, \
         patch("tasks.deep_analyze_event.apply_async") as analyse:
        for _ in range(3):
            tasks.retry_deferred_entry.run(7)
    execute.assert_not_called()
    assert analyse.call_count == 1


def test_fresh_approval_still_executes():
    with patch("db.get_approval_by_id", return_value=_approval(2)), \
         patch("db.has_newer_buy_approval", return_value=False), \
         patch("db.get_latest_signal_for", return_value=None), \
         patch("db.update_approval_status") as status, \
         patch("execution.execute_approved", return_value=True) as execute, \
         patch("tasks.deep_analyze_event.apply_async") as analyse:
        tasks.retry_deferred_entry.run(7)
    execute.assert_called_once()
    analyse.assert_not_called()
    status.assert_called_once_with(7, "APPROVED", reason=None)


def test_stale_approval_is_only_expired_when_expire_only_is_on():
    with patch("config.STALE_ENTRY_EXPIRE_ONLY", True), \
         patch("db.get_approval_by_id", return_value=_approval(3185)), \
         patch("db.expire_failed_entry", return_value=True) as expire, \
         patch("execution.execute_approved") as execute, \
         patch("tasks.deep_analyze_event.apply_async") as analyse:
        tasks.retry_deferred_entry.run(7)
    execute.assert_not_called()
    analyse.assert_not_called()
    assert expire.call_args.args[0] == 7 and "not re-analysed" in expire.call_args.args[1]


# ── the age rule runs on the first retry after a deferral only (limitations
# audit 2026-12-06 15:23 #5): a running gap, stale-price or re-size chain is
# bounded by its own retry cap and is not cut by the hours it spends.

def _retry(approval, *attempts):
    with patch("db.get_approval_by_id", return_value=approval), \
         patch("db.has_newer_buy_approval", return_value=False), \
         patch("db.get_latest_signal_for", return_value=None), \
         patch("db.update_approval_status"), \
         patch("db.expire_failed_entry", return_value=True) as expire, \
         patch("db.log_activity"), \
         patch("execution.execute_approved", return_value=True) as execute, \
         patch("tasks.deep_analyze_event.apply_async") as analyse:
        tasks.retry_deferred_entry.run(7, *attempts)
    return expire, execute, analyse


@pytest.mark.parametrize("attempts", [(), (1,), (1, 1), (1, 1, 1)])
def test_the_first_run_is_aged_out(attempts):
    expire, execute, analyse = _retry(_approval(17), *attempts)
    execute.assert_not_called()
    expire.assert_called_once()
    analyse.assert_called_once()


@pytest.mark.parametrize("attempts", [(2,), (3, 1, 1), (1, 2), (2, 3), (1, 1, 2)])
def test_a_running_chain_is_not_cut_by_the_age_rule(attempts):
    """gap re-check (gap+1), stale-price re-check (price+1), re-size re-check
    (recheck+1): past 16 h by now, still executed through its own guards."""
    expire, execute, analyse = _retry(_approval(17), *attempts)
    execute.assert_called_once()
    gap, price = (attempts + (1, 1))[:2]
    assert execute.call_args.kwargs["gap_retry_attempt"] == gap
    assert execute.call_args.kwargs["price_retry_attempt"] == price
    expire.assert_not_called()
    analyse.assert_not_called()


@pytest.mark.switches(DEFERRED_BUY_SPACING_S=0)   # two runs back to back
def test_a_chain_that_crosses_16h_after_its_first_run():
    """First run at 15.9 h executes (say a pending gap); its gap re-check at
    16.1 h is not aged out."""
    _, execute, _ = _retry(_approval(15.9))
    execute.assert_called_once()
    expire, execute, analyse = _retry(_approval(16.1), 2)
    execute.assert_called_once()
    expire.assert_not_called()
    analyse.assert_not_called()
