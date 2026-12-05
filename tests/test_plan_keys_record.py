"""Plan keys, record only (PLAN_KEYS_RECORD_ENABLED; audit 2256, roadmap
04fc): a REVISE observation says whether any buy filled since the revised
plan was written and whether its catalyst date was already past then; each
position_exit_frame row carries the ticker's active plan and its distances.
When a plan revises or closes is unchanged."""
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

import db
import tasks
from agents import plans

pytestmark = pytest.mark.switches(PLAN_KEYS_RECORD_ENABLED=True)

TODAY = date(2026, 10, 29)
NOW = datetime(2026, 10, 29, 15, 0, tzinfo=timezone.utc)
CREATED = NOW - timedelta(days=2)          # 2026-10-27 15:00 UTC = 11:00 ET

PARSED = {
    "valuation": {"bull_case_target": "$650 (12 months)", "downside_scenario": "$480"},
    "catalyst": {"event": "Q1 earnings", "date": "2026-11-20"},
    "expectation_gap": {"primary_risk": "capex slowdown"},
    "thesis_bucket": "Accelerator", "thesis_summary": "AI capex beneficiary",
}
MOVED = {**PARSED, "valuation": {"bull_case_target": "$800", "downside_scenario": "$480"}}


@pytest.fixture(autouse=True)
def _quiet_reads():
    """No broker, closed-outcome or ladder read (as tests/test_plans.py)."""
    with patch("tasks._broker_held", return_value=(None, "no_snapshot", {})), \
         patch("db.outcome_closed_since", return_value=None), \
         patch("db.get_trade_ladder", return_value=None):
        yield


def _plan(**kw):
    p = plans.plan_from_verdict("NVDA", PARSED, 7, 540.0, TODAY)
    p.update(id=1, created_at=CREATED, last_seen_at=None, revision=0)
    p.update(kw)
    return p


def _revise(plan, buys=None, buys_exc=None, stop=None):
    stop = stop if stop is not None else {"entry_price": 540.0, "stop_price": 480.0}
    read = (MagicMock(side_effect=buys_exc) if buys_exc else MagicMock(return_value=buys))
    with patch("db.get_position_stop", return_value=stop), \
         patch("db.get_active_plan", return_value=plan), patch("db.touch_plan"), \
         patch("db.insert_plan", return_value=8), \
         patch("db.buy_trades_since", read):
        r = plans.observe("NVDA", MOVED, "ADD", 8, "Current Price: $545.00", now=NOW)
    return r, read


# --- the REVISE record ---------------------------------------------------------

def test_revise_with_no_buy_since_the_plan_is_from_unexecuted():
    r, read = _revise(_plan())
    assert r["relation"] == "REVISE"
    assert r["new_plan_id"] == 8
    assert r["revise_from_unexecuted"] is True
    assert r["buys_since_plan"] is None
    assert r["revise_fill_check"] == "ok"
    assert read.call_args.args == ("NVDA", CREATED, NOW)


def test_revise_after_a_buy_fill_is_not_from_unexecuted():
    buys = {"n": 2, "last_trade_id": 91, "last_recorded_at": "2026-10-28T14:31:00+00:00"}
    r, _ = _revise(_plan(), buys=buys)
    assert r["revise_from_unexecuted"] is False
    assert r["buys_since_plan"] == buys


def test_a_failed_trades_read_is_unknown_and_the_revision_still_lands():
    r, _ = _revise(_plan(), buys_exc=RuntimeError("db"))
    assert r["relation"] == "REVISE"
    assert r["new_plan_id"] == 8
    assert r["revise_from_unexecuted"] is None
    assert r["revise_fill_check"] == "error:RuntimeError"


def test_a_plan_without_created_at_is_not_checked():
    r, read = _revise(_plan(created_at=None))
    assert r["revise_from_unexecuted"] is None
    assert r["revise_fill_check"] == "no_created_at"
    assert r["revised_plan_created_date"] is None
    assert r["catalyst_date_before_created"] is None
    assert read.call_count == 0


@pytest.mark.parametrize("cdate,want", [(date(2026, 10, 26), True), (date(2026, 10, 27), False),
                                        (date(2026, 11, 20), False), (None, None)])
def test_catalyst_date_before_created_uses_the_et_created_date(cdate, want):
    r, _ = _revise(_plan(catalyst_date=cdate))
    assert r["revised_plan_created_date"] == "2026-10-27"
    assert r["catalyst_date_before_created"] is want


def test_created_date_is_the_et_date_not_utc():
    # 2026-10-28 02:00 UTC is 10-27 22:00 ET.
    created = datetime(2026, 10, 28, 2, 0, tzinfo=timezone.utc)
    r, _ = _revise(_plan(created_at=created, catalyst_date=date(2026, 10, 27)))
    assert r["revised_plan_created_date"] == "2026-10-27"
    assert r["catalyst_date_before_created"] is False


def test_record_never_raises_on_a_malformed_plan():
    out = plans._revise_execution_record("NVDA", {"created_at": "not a datetime"}, NOW)
    assert out == {"revise_fill_check": "error:AttributeError"}


@pytest.mark.switches(PLAN_KEYS_RECORD_ENABLED=False)
def test_switch_off_adds_no_key_and_no_read():
    r, read = _revise(_plan())
    assert r["relation"] == "REVISE"
    assert "revise_from_unexecuted" not in r
    assert "revise_fill_check" not in r
    assert read.call_count == 0


def test_only_revise_carries_it():
    plan = _plan()
    with patch("db.get_position_stop", return_value={"entry_price": 540.0, "stop_price": 480.0}), \
         patch("db.get_active_plan", return_value=plan), patch("db.touch_plan"), \
         patch("db.buy_trades_since") as read:
        r = plans.observe("NVDA", PARSED, "HOLD", 7, "Current Price: $545.00", now=NOW)
    assert r["relation"] == "FOLLOW"
    assert "revise_fill_check" not in r
    assert read.call_count == 0


def test_revise_rule_is_unchanged():
    """The same verdicts revise, with the record on or off."""
    plan = _plan()
    new = plans.plan_from_verdict("NVDA", MOVED, 8, 545.0, TODAY)
    assert plans.classify(plan, "ADD", new, 545.0, TODAY, held=True)["relation"] == "REVISE"
    same = plans.plan_from_verdict("NVDA", PARSED, 8, 545.0, TODAY)
    assert plans.classify(plan, "ADD", same, 545.0, TODAY, held=True)["relation"] != "REVISE"


# --- db.buy_trades_since --------------------------------------------------------

def _cursor_conn(row):
    cur = MagicMock()
    cur.fetchone.return_value = row
    conn = MagicMock()
    conn.cursor.return_value.__enter__.return_value = cur
    return conn, cur


def test_buy_trades_since_reads_buys_after_since_up_to_until():
    at = datetime(2026, 10, 28, 14, 31, tzinfo=timezone.utc)
    conn, cur = _cursor_conn((2, 91, at))
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
        out = db.buy_trades_since("NVDA", CREATED, NOW)
    assert out == {"n": 2, "last_trade_id": 91, "last_recorded_at": at.isoformat()}
    assert cur.execute.call_args_list[0].args == ("SET LOCAL statement_timeout = 3000",)
    sql, args = cur.execute.call_args.args
    assert "side='BUY'" in sql
    assert "timestamp > %s" in sql
    assert "timestamp <= %s" in sql
    assert args == ("NVDA", db.TRADING_ENV, CREATED, NOW)
    assert conn.rollback.call_count == 1
    assert conn.commit.call_count == 0


def test_buy_trades_since_none_without_rows_and_raises_on_error():
    conn, _ = _cursor_conn(None)
    with patch("db._get_conn", return_value=conn), patch("db._put_conn"):
        assert db.buy_trades_since("NVDA", CREATED) is None
    bad = MagicMock()
    bad.cursor.side_effect = RuntimeError("db")
    with patch("db._get_conn", return_value=bad), patch("db._put_conn"):
        with pytest.raises(RuntimeError):
            db.buy_trades_since("NVDA", CREATED)


# --- exit frame plan keys --------------------------------------------------------

_BARS = [{"date": "2026-11-05", "close": 100.0}, {"date": "2026-11-06", "close": 200.0}]
_ACTIVE = {"id": 41, "revision": 37, "source": "analyst", "invalidation_price": 180.0,
           "target_price": 250.0, "t1": 220.0, "horizon_end": date(2026, 11, 20),
           "catalyst_date": date(2026, 11, 5)}


def _keys(plan=_ACTIVE, plan_exc=None, nxt=date(2026, 11, 19), nxt_exc=None, bars=_BARS,
          today="2026-11-06"):
    gp = MagicMock(side_effect=plan_exc) if plan_exc else MagicMock(return_value=plan)
    ge = MagicMock(side_effect=nxt_exc) if nxt_exc else MagicMock(return_value=nxt)
    with patch("db.get_active_plan", gp), patch("db.get_next_earnings", ge):
        out = tasks._exit_frame_plan_keys("NVDA", bars, today)
    return out, gp, ge


def test_exit_frame_plan_keys_from_the_active_plan():
    out, gp, ge = _keys()
    assert out == {"plan_read": "ok", "plan_id": 41, "plan_revision": 37, "plan_source": "analyst",
                   "invalidation_vs_close_pct": -10.0, "target_vs_close_pct": 25.0,
                   "t1_vs_close_pct": 10.0, "horizon_days_left": 14, "catalyst_date_past": True,
                   "next_print_read": "ok", "next_print_days": 13}
    assert gp.call_args.args == ("NVDA",)
    assert gp.call_args.kwargs == {"strict": True}
    assert ge.call_args.kwargs == {"strict": True}


def test_no_plan_still_records_the_next_print():
    out, _, _ = _keys(plan=None)
    assert out["plan_read"] == "no_plan"
    assert out["plan_id"] is None
    assert out["horizon_days_left"] is None
    assert out["next_print_days"] == 13


def test_missing_levels_and_dates_are_none():
    plan = {**_ACTIVE, "t1": None, "target_price": 0, "horizon_end": None, "catalyst_date": None}
    out, _, _ = _keys(plan=plan)
    assert out["t1_vs_close_pct"] is None
    assert out["target_vs_close_pct"] is None
    assert out["horizon_days_left"] is None
    assert out["catalyst_date_past"] is None
    assert out["invalidation_vs_close_pct"] == -10.0


def test_no_close_gives_no_distances():
    out, _, _ = _keys(bars=[])
    assert out["plan_id"] == 41
    assert out["invalidation_vs_close_pct"] is None
    assert out["t1_vs_close_pct"] is None


def test_catalyst_today_is_not_past():
    out, _, _ = _keys(plan={**_ACTIVE, "catalyst_date": date(2026, 11, 6)})
    assert out["catalyst_date_past"] is False


def test_read_errors_are_named_not_raised():
    out, _, _ = _keys(plan_exc=RuntimeError("db"), nxt_exc=ValueError("x"))
    assert out["plan_read"] == "error:RuntimeError"
    assert out["plan_id"] is None
    assert out["next_print_read"] == "error:ValueError"
    assert out["next_print_days"] is None


def test_no_earnings_row():
    out, _, _ = _keys(nxt=None)
    assert out["next_print_read"] == "no_row"
    assert out["next_print_days"] is None


def test_bad_today_never_raises():
    out, _, _ = _keys(today="not a date")
    assert out == {"plan_read": "error:ValueError"}


@pytest.mark.switches(PLAN_KEYS_RECORD_ENABLED=False)
def test_exit_frame_switch_off_is_empty_and_reads_nothing():
    out, gp, ge = _keys()
    assert out == {}
    assert gp.call_count == 0
    assert ge.call_count == 0


def test_task_writes_the_keys_on_each_frame_row():
    stop = {"ticker": "NVDA", "entry_price": 100.0, "stop_price": 92.0,
            "thesis_bucket": "Compounder", "trailing_active": False,
            "profit_target_taken": False, "opened_at": "2026-10-01 14:00:00"}
    client = MagicMock()
    client.get_all_positions.return_value = [MagicMock(symbol="NVDA", qty=1)]
    with patch("tasks.book_gap_risk_record", return_value=False), \
         patch("tasks.book_deployment_record", return_value=False), \
         patch("tasks._add_open_risk_to_stop"), \
         patch("db.get_all_position_stops", return_value=[stop]), \
         patch("db.get_price_history", return_value=_BARS), \
         patch("tasks._get_client", return_value=client), \
         patch("db.get_active_plan", return_value=_ACTIVE), \
         patch("db.get_next_earnings", return_value=None), \
         patch("db.log_activity_direct") as act:
        tasks.position_exit_frame()
    row = act.call_args.args[4]
    assert row["plan_read"] == "ok"
    assert row["plan_id"] == 41
    assert row["t1_vs_close_pct"] == 10.0
    assert row["next_print_read"] == "no_row"
    assert row["gain_pct"] == 100.0          # the frame itself is unchanged


def test_template_shas_unchanged():
    from agents import analyst
    assert analyst._template_shas() == {
        "prompt_template_sha": "20741dbf0d97", "brief_template_sha": "2d7efec589d0",
        "prompt_template_full_sha": "9ff2d21497b2", "brief_template_full_sha": "a994de527dcd",
        "prompt_db_queries_sha": "1ce9c6ccff32", "addon_template_sha": "ea7b89255103"}
