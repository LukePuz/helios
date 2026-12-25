"""refresh_price_history logs one summary line with each hook's result
(audit 2026-12-01 14:53 #4: the hooks logged nothing on success)."""
from unittest.mock import patch

import tasks
from agents import crew


def _run(caplog, reclaim):
    with patch("ingestion.price_history.refresh_all_price_history", return_value=3), \
         patch.object(tasks, "_heartbeat_ok"), \
         patch.object(tasks, "_heartbeat_fail") as hf, \
         patch.object(tasks, "_check_pending_entries", return_value=2), \
         patch.object(crew, "_check_entry_gate_reclaims", **reclaim), \
         patch.object(crew, "_check_unrouted_verdict_forwards", return_value=0), \
         patch.object(tasks, "_log_plan_cross_section", return_value=14), \
         patch.object(tasks, "_log_book_plans", return_value=27), \
         patch.object(tasks, "_log_borrow_snapshot", return_value=1), \
         patch.object(tasks, "_check_tranche2_shadow", return_value=1), \
         patch.object(tasks, "_check_c6_bar_outcomes", return_value=5), \
         caplog.at_level("INFO"):
        tasks.refresh_price_history.run()
    hf.assert_not_called()


def test_summary_line_names_each_hook_count(caplog):
    _run(caplog, {"return_value": 4})
    assert ("Price history hooks: pending_entries=2, entry_gate_reclaims=4, "
            "unrouted_verdict_forwards=0, plan_cross_section=14, book_plans=27, tranche2_shadow=1, "
            "c6_bar_outcomes=5, borrow_snapshot=1") in caplog.text


def test_a_failed_hook_shows_as_failed_and_the_rest_still_run(caplog):
    _run(caplog, {"side_effect": RuntimeError("boom")})
    assert "entry_gate_reclaims=failed, unrouted_verdict_forwards=0" in caplog.text
    assert "c6_bar_outcomes=5, borrow_snapshot=1" in caplog.text


def test_a_non_int_result_is_shown_as_unknown(caplog):
    _run(caplog, {"return_value": None})
    assert "entry_gate_reclaims=?" in caplog.text
