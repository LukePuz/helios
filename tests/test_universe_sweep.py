"""The scheduled pass over the watchlist (tasks.universe_sweep and its
per-name job, config.UNIVERSE_SWEEP_ENABLED). No broker, model or database."""
from datetime import date, datetime
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest

import config
import tasks
from agents import crew

ET = ZoneInfo("America/New_York")
MON = datetime(2026, 12, 28, 6, 0, tzinfo=ET)
WL = {"NVDA": {}, "AMD": {}, "CRWD": {}, "MU": {}}
on = pytest.mark.switches(UNIVERSE_SWEEP_ENABLED=True, UNIVERSE_SWEEP_CUTOFF_ET=(9, 15))


def _dispatch(now=MON, positions=None, state=None, not_stored=()):
    job, setter, act = MagicMock(), MagicMock(return_value=list(not_stored)), MagicMock()
    with patch("ibkr.IBKRClient"), patch.object(crew, "_get_positions", return_value=positions), \
         patch("knowledge_loader.load_watchlist", return_value=dict(WL)), \
         patch("db.get_state_strict", return_value=state), patch("db.set_state_verified", setter), \
         patch("db.log_activity", act), patch.object(tasks.universe_sweep_name, "apply_async", job):
        return tasks.universe_sweep(now=now), job, setter, act


@on
def test_queues_every_name_not_held_once_on_the_last_llm_queue():
    out, job, setter, act = _dispatch(positions={"NVDA": {}})
    assert out == {"status": "queued", "names": 3, "held": 1}
    names = [c.kwargs["args"][0] for c in job.call_args_list]
    assert sorted(names) == ["AMD", "CRWD", "MU"]
    for c in job.call_args_list:
        assert c.kwargs["queue"] == tasks.SHADOW_LLM_QUEUE and c.kwargs["args"][1] == "2026-12-28"
        assert c.kwargs["expires"] == MON.replace(hour=9, minute=15)
    assert setter.call_args.args[0][0][1] == "2026-12-28"
    extra = act.call_args.args[4]
    assert extra["queued"] == names and extra["held"] == ["NVDA"]


@on
def test_only_once_a_day():
    out, job, _, _ = _dispatch(positions={}, state="2026-12-28")
    assert out == {"status": "already_queued"} and not job.called


@on
def test_a_mark_that_did_not_land_queues_nothing():
    out, job, _, act = _dispatch(positions={}, not_stored=["universe_sweep_day_live"])
    assert out == {"status": "not_marked"} and not job.called and not act.called


@on
def test_an_unreadable_broker_leaves_the_day_to_the_next_run():
    out, job, setter, _ = _dispatch(positions=None)
    assert out == {"status": "no_broker"} and not job.called and not setter.called


@on
@pytest.mark.parametrize("now", [
    datetime(2026, 12, 25, 6, 0, tzinfo=ET),     # holiday
    datetime(2026, 12, 26, 6, 0, tzinfo=ET),     # Saturday
    datetime(2026, 12, 28, 9, 15, tzinfo=ET),    # at the cutoff
    datetime(2026, 12, 28, 11, 0, tzinfo=ET),    # a late boot
])
def test_no_pass_off_session_days_or_from_the_cutoff(now):
    out, job, setter, _ = _dispatch(now=now, positions={})
    assert out == {} and not job.called and not setter.called


def test_off_by_default_does_nothing():
    with patch.object(config, "UNIVERSE_SWEEP_ENABLED", False):
        out, job, _, _ = _dispatch(positions={})
        assert out == {} and not job.called
        assert tasks.universe_sweep_name("AMD", "2026-12-28", now=MON) == "skipped"
        assert tasks.universe_sweep_summary(now=MON) == {}


def test_order_is_fixed_by_the_day_and_differs_between_days():
    names = [f"T{i}" for i in range(40)]
    a = tasks._sweep_order(names, date(2026, 12, 28))
    assert a == tasks._sweep_order(list(reversed(names)), date(2026, 12, 28))
    assert sorted(a) == sorted(names) and a != tasks._sweep_order(names, date(2026, 12, 29))


@on
def test_name_job_runs_the_scan_path_and_skips_late_held_or_other_days():
    with patch.object(tasks, "_held_tickers", return_value={"NVDA"}), \
         patch.object(crew, "sweep_ticker", return_value=[{"action": "WATCH"}]) as sw:
        assert tasks.universe_sweep_name("AMD", "2026-12-28", now=MON) == "WATCH"
        assert tasks.universe_sweep_name("NVDA", "2026-12-28", now=MON) == "held"
        assert tasks.universe_sweep_name("AMD", "2026-12-24", now=MON) == "skipped"
        assert tasks.universe_sweep_name("AMD", "2026-12-28", now=MON.replace(hour=9, minute=15)) == "skipped"
        assert sw.call_count == 1
        sw.return_value = []
        assert tasks.universe_sweep_name("AMD", "2026-12-28", now=MON) == "no_verdict"


def _sweep(positions, results):
    batch, route = MagicMock(return_value=results), MagicMock()
    with patch("agents.market_regime.get_cached_regime", return_value={"regime": "Neutral"}), \
         patch("agents.analyst.analyze_batch", batch), patch("ibkr.IBKRClient"), \
         patch("knowledge_loader.get_watchlist_entry",
               side_effect=lambda t: {"role": "Compounder", "tier": "Core", "sector": "Chips"} if t == "AMD" else None), \
         patch.object(crew, "_get_positions", return_value=positions), \
         patch.object(crew, "_route_to_approval", route), patch.object(crew, "_c6_bar_unrouted"):
        return crew.sweep_ticker("AMD"), crew.sweep_ticker("ZZZ"), batch, route


def test_a_pass_routes_like_any_other_verdict_and_the_path_is_recorded():
    buy = {"ticker": "AMD", "action": "OPEN", "conviction": 7, "pass_to_risk": True}
    out, unknown, batch, route = _sweep({}, [buy])
    assert out == [buy] and unknown == [] and batch.call_count == 1 and route.call_count == 1
    assert batch.call_args.kwargs["path"] == "universe_sweep"
    assert batch.call_args.args[0][0]["role"] == "Compounder"


def test_without_a_broker_the_name_is_not_analyzed():
    out, _, batch, route = _sweep(None, [])
    assert out == [] and not batch.called and not route.called


def test_a_name_bought_since_the_pass_was_queued_is_left_out():
    out, _, batch, route = _sweep({"AMD": {}}, [])
    assert out == [] and not batch.called and not route.called


def test_analyze_batch_stamps_the_path():
    from agents import analyst
    for path, source in (("universe_sweep", "universe_sweep"), ("daily_scan", "scanner")):
        with patch.object(analyst, "analyze", return_value={"ticker": "AMD"}) as an, \
             patch("context_engine.build_scan_brief", return_value="b"), \
             patch.object(crew, "_get_price", return_value=1.0):
            analyst.analyze_batch([{"ticker": "AMD"}], positions={}, path=path)
        t = an.call_args.kwargs["trigger"]
        assert (t["path"], t["source"]) == (path, source)


@on
def test_summary_lists_the_names_without_a_verdict():
    with patch("db.get_universe_sweep_coverage", return_value=(["AMD", "MU", "CRWD"], ["MU", "OTHER"])), \
         patch("db.log_activity") as act:
        assert tasks.universe_sweep_summary(now=MON) == {"queued": 3, "missed": ["AMD", "CRWD"]}
    assert act.call_args.args[4]["with_verdict"] == 1


def test_schedule_and_shipped_switch():
    import re
    from pathlib import Path
    s = tasks.app.conf.beat_schedule
    assert s["universe-sweep"]["task"] == "tasks.universe_sweep" and s["universe-sweep"]["options"]["queue"] == "ops"
    assert s["universe-sweep-summary"]["task"] == "tasks.universe_sweep_summary"
    assert re.search(r"^UNIVERSE_SWEEP_ENABLED = (True|False)$", Path(config.__file__).read_text(), re.M)
