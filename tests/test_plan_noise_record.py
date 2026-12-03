"""batch-1135 row 7 (audit 2026-11-26 08:53 #1, #3, #4): record-only plan
keys. Per-trigger noise in level_dispersion, the month-only flag's cluster
exclusion beside it, born_past_catalyst on plan records and PLAN_LEVEL_HIT
rows, and session_open on every plan record. No level, REVISE decision or
watcher behaviour changes."""
import inspect
from datetime import date, datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest

import market_calendar
import tasks
from agents import plans
import test_plans as _tp      # its _plan / _watch_rows (a module import: no re-collection)

NY = ZoneInfo("America/New_York")


def _et(y, m, d, h, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=NY)


def _disp(parsed, rows):
    with patch("db.get_recent_verdict_levels", return_value=rows):
        return plans._level_dispersion("NVDA", parsed)


def _row(ret, down, cdate):
    return {"expected_return_pct": ret, "expected_downside_pct": down, "catalyst_date": cdate}


# --- (a) per-trigger noise -------------------------------------------------

def test_invalidation_noise_is_the_target_measure_on_the_downside_percent():
    parsed = {"expected_return_pct": 20.0, "expected_downside_pct": -15.0,
              "catalyst": {"date": "2026-11-30"}}
    d = _disp(parsed, [_row(21.0, -30.0, "2026-11-23"), _row(22.0, -5.0, "2026-11-23")])
    # downs -15, -30, -5: pairwise gaps 15, 10, 25 -> median 15; median d -15
    assert d["invalidation_noise_frac"] == round(15 / 85, 4)
    assert d["revise_within_noise_by_trigger"]["invalidation"] is True
    # The target's flag is the existing key, unchanged (gaps 1, 2, 1 -> 1 / 121)
    assert d["revise_within_noise"] is False
    assert d["revise_within_noise_by_trigger"]["target"] is False


def test_tight_downsides_are_not_noise():
    parsed = {"expected_return_pct": 20.0, "expected_downside_pct": -10.0}
    d = _disp(parsed, [_row(20.0, -11.0, None), _row(20.0, -12.0, None)])
    assert d["invalidation_noise_frac"] == round(1 / 89, 4)
    assert d["revise_within_noise_by_trigger"]["invalidation"] is False


def test_catalyst_date_rates_are_raw_and_its_noise_flag_is_always_null():
    """Newest first: this verdict 11-30, then 11-23, 11-30, 11-30, "2026-11"
    (read as 11-30, as REVISE reads it). Consecutive flips 2 of 4; pairs
    that differ 4 of 10 (11-23 against each of the other four)."""
    parsed = {"expected_return_pct": 20.0, "expected_downside_pct": -10.0,
              "catalyst": {"date": "2026-11-30"}}
    rows = [_row(20.0, -10.0, "2026-11-23"), _row(20.0, -10.0, "2026-11-30"),
            _row(20.0, -10.0, "2026-11-30"), _row(20.0, -10.0, "2026-11")]
    d = _disp(parsed, rows)
    assert d["n_catalyst_date"] == 5
    assert d["catalyst_date_flip_rate"] == 0.5
    assert d["catalyst_date_pairwise_differ_frac"] == 0.4
    assert d["revise_within_noise_by_trigger"]["catalyst_date"] is None
    assert d["catalyst_dates_distinct"] == 3        # the existing raw-string count, unchanged


def test_unparseable_catalyst_dates_are_left_out():
    parsed = {"expected_return_pct": 20.0, "catalyst": {"date": "Q4 2026"}}
    d = _disp(parsed, [_row(20.0, None, "2026-12-05"), _row(20.0, None, "soon"),
                       _row(20.0, None, "2026-12-09")])
    assert d["n_catalyst_date"] == 2
    assert d["catalyst_date_flip_rate"] == 1.0 and d["catalyst_date_pairwise_differ_frac"] == 1.0


def test_under_two_values_every_new_key_is_null():
    d = _disp({"expected_return_pct": 20.0, "expected_downside_pct": -10.0,
               "catalyst": {"date": "2026-11-30"}}, [])
    assert d["invalidation_noise_frac"] is None
    assert d["catalyst_date_flip_rate"] is None and d["catalyst_date_pairwise_differ_frac"] is None
    assert d["revise_within_noise_by_trigger"] == {"target": None, "invalidation": None,
                                                   "catalyst_date": None}


def test_the_existing_keys_are_unchanged_by_the_new_ones():
    """The same inputs give the same old keys with the new block patched
    out; a failure in the new block keeps them and names the error."""
    parsed = {"expected_return_pct": 80.6, "expected_downside_pct": -15.0,
              "catalyst": {"date": "2026-11-17"}}
    rows = [_row(20.0, -10.0, "2026-11-17"), _row(40, -10.0, "2026-11")]
    new = _disp(parsed, rows)
    with patch.object(plans, "_trigger_noise", return_value={}):
        old = _disp(parsed, rows)
    assert {k: new[k] for k in old} == old
    with patch.object(plans, "_trigger_noise", side_effect=ZeroDivisionError()):
        broken = _disp(parsed, rows)
    assert {k: broken[k] for k in old} == old
    assert broken["trigger_noise_error"] == "ZeroDivisionError"


def test_a_read_error_still_records_this_verdict_alone():
    with patch("db.get_recent_verdict_levels", side_effect=RuntimeError("db")):
        d = plans._level_dispersion("X", {"expected_return_pct": 10, "catalyst": {"date": "2026-12-01"}})
    assert d["status"] == "read_error:RuntimeError"
    assert d["n_catalyst_date"] == 1 and d["catalyst_date_flip_rate"] is None


# --- (b) month-only flag: cluster dates -----------------------------------

_CLUSTER = "Upcoming earnings reports from key tech companies (XLK sector_earnings_cluster on 2026-11-30)"


def _trig(old_date, new_date, old_event=None, new_event=None, **new_kw):
    plan = _tp._plan(catalyst_date=old_date, catalyst_event=old_event)
    new = {**plan, "catalyst_date": new_date, "catalyst_event": new_event, **new_kw}
    return plans._revise_triggers(plan, new)


def test_the_nvda_holiday_pair_flags_and_is_excluded():
    """Plan 56 (11-30, the XLK cluster) to 57 (11-23): the old flag fires,
    unchanged, and the new key marks it as a cluster date."""
    r = _trig(date(2026, 11, 30), date(2026, 11, 23), _CLUSTER, "Jensen Huang's return as CEO")
    assert r["catalyst_month_only_pair"] is True
    assert r["catalyst_month_only_cluster_excluded"] is True


@pytest.mark.parametrize("old, new, old_ev, new_ev, pair, excluded", [
    (date(2026, 11, 23), date(2026, 11, 30), None, _CLUSTER, True, True),     # either order
    (date(2026, 11, 30), date(2026, 11, 4), "Q3 earnings", None, True, False),  # a month-only date
    (date(2026, 11, 4), date(2026, 11, 30), _CLUSTER, None, True, False),     # cluster text on the other side
    (date(2026, 11, 20), date(2026, 11, 4), _CLUSTER, _CLUSTER, False, False),  # no month end
    (date(2026, 11, 30), date(2026, 12, 4), _CLUSTER, None, False, False),    # different months
])
def test_cluster_exclusion_cases(old, new, old_ev, new_ev, pair, excluded):
    r = _trig(old, new, old_ev, new_ev)
    assert r["catalyst_month_only_pair"] is pair
    assert r["catalyst_month_only_cluster_excluded"] is excluded


def test_not_excluded_when_another_trigger_fired():
    r = _trig(date(2026, 11, 30), date(2026, 11, 23), _CLUSTER, None, target_price=800.0)
    assert r["revise_triggers"] == ["target", "catalyst_date"]
    assert r["catalyst_month_only_pair"] is False
    assert r["catalyst_month_only_cluster_excluded"] is False


def test_the_revise_rule_and_its_keys_through_classify():
    plan = _tp._plan(catalyst_date=date(2026, 11, 30), catalyst_event=_CLUSTER)
    new = {**plan, "catalyst_date": date(2026, 11, 23), "catalyst_event": "Huang"}
    out = plans.classify(plan, "ADD", new, 545.0, _tp.TODAY, held=True)
    assert out["relation"] == "REVISE" and out["revise_triggers"] == ["catalyst_date"]
    assert out["catalyst_month_only_pair"] is True and out["catalyst_month_only_cluster_excluded"] is True


# --- (c) born_past_catalyst -------------------------------------------------

@pytest.mark.parametrize("cdate, want", [
    (date(2026, 11, 23), True),       # plan 57: catalyst 11-23, written 11-26
    (date(2026, 11, 26), False),      # the birth day itself is not past
    (date(2026, 11, 30), False),
    (None, None),
])
def test_born_past_catalyst_on_the_horizon_record(cdate, want):
    plan = {"catalyst_date": cdate, "horizon_end": date(2027, 5, 25)}
    rec = plans._horizon_record(plan, date(2026, 11, 26))
    assert rec["born_past_catalyst"] is want
    # The keys before it are as they were.
    assert set(rec) == {"horizon_basis", "catalyst_on_or_before_today", "catalyst_days_from_today",
                        "horizon_days", "born_past_catalyst"}


def test_plan_born_past_catalyst_uses_the_et_birth_date():
    late = datetime(2026, 11, 27, 3, 0, tzinfo=timezone.utc)       # 11-26 22:00 ET
    assert plans.plan_born_past_catalyst({"catalyst_date": date(2026, 11, 26), "created_at": late}) is False
    assert plans.plan_born_past_catalyst({"catalyst_date": date(2026, 11, 25), "created_at": late}) is True
    assert plans.plan_born_past_catalyst({"catalyst_date": None, "created_at": late}) is None
    assert plans.plan_born_past_catalyst({"catalyst_date": date(2026, 11, 25)}) is None
    assert plans.plan_born_past_catalyst({"catalyst_date": date(2026, 11, 25), "created_at": "x"}) is None
    assert plans.plan_born_past_catalyst(None) is None


def test_plan_level_hit_rows_carry_born_past_catalyst():
    today = datetime.now(NY).date()
    born_past = _tp._plan(catalyst_date=today - timedelta(days=10),
                          created_at=datetime.now(timezone.utc) - timedelta(days=2),
                          horizon_end=today + timedelta(days=30))
    rows = _tp._watch_rows(born_past, {})
    assert [p["kind"] for _, p in rows] == ["catalyst_passed"]
    assert rows[0][1]["born_past_catalyst"] is True
    later = _tp._plan(catalyst_date=today - timedelta(days=1),
                      created_at=datetime.now(timezone.utc) - timedelta(days=5),
                      horizon_end=today + timedelta(days=30))
    rows = _tp._watch_rows(later, {})
    assert rows[0][1]["kind"] == "catalyst_passed" and rows[0][1]["born_past_catalyst"] is False


# --- (d) session_open -------------------------------------------------------

@pytest.mark.parametrize("et, want", [
    (_et(2026, 11, 26, 7, 57), False),     # the NVDA holiday REVISE (Thanksgiving)
    (_et(2026, 11, 26, 12), False),        # a full-day holiday, midday
    (_et(2026, 11, 27, 12, 59), True),     # early close day, before 13:00
    (_et(2026, 11, 27, 13), False),        # early close day, at 13:00
    (_et(2026, 11, 30, 9, 30), True),      # the open
    (_et(2026, 11, 30, 9, 29), False),
    (_et(2026, 11, 30, 16), False),        # the close itself
    (_et(2026, 11, 28, 12), False),        # Saturday
])
def test_is_regular_session(et, want):
    assert market_calendar.is_regular_session(et) is want


def test_is_regular_session_is_the_row_4_helper_negated():
    for day in ((2026, 11, 25), (2026, 11, 26), (2026, 11, 27), (2027, 12, 24)):
        for h in range(24):
            for mi in (0, 15, 30, 45):
                et = _et(*day, h, mi)
                assert market_calendar.is_regular_session(et) is (not tasks._outside_rth_calendar(et)), et


@pytest.mark.parametrize("bad", [None, "not a time", object(), date(2026, 11, 30)])
def test_is_regular_session_never_raises(bad):
    assert market_calendar.is_regular_session(bad) is None
    assert market_calendar.is_regular_session(
        _et(market_calendar.CALENDAR_LAST_YEAR + 1, 3, 1, 12)) is None


@pytest.mark.parametrize("now, want", [
    (datetime(2026, 11, 26, 12, 57, tzinfo=timezone.utc), False),    # 07:57 ET, Thanksgiving
    (datetime(2026, 11, 27, 17, 0, tzinfo=timezone.utc), True),      # 12:00 ET, early close day
    (datetime(2026, 11, 27, 18, 30, tzinfo=timezone.utc), False),    # 13:30 ET, after the early close
])
def test_observe_records_session_open_on_every_relation(now, want):
    for rel in ("REVISE", "FOLLOW", "NO_PLAN", "ERROR"):
        with patch.object(plans, "_observe", return_value={"relation": rel}), \
             patch.object(plans, "_level_dispersion", return_value={"n": 1}):
            out = plans.observe("NVDA", {}, "ADD", 7, "", now=now)
        assert out["session_open"] is want and out["level_dispersion"] == {"n": 1}


def test_observe_session_open_failure_is_null_and_keeps_the_record():
    with patch.object(plans, "_observe", return_value={"relation": "FOLLOW", "plan_id": 3}), \
         patch.object(plans, "_level_dispersion", return_value={"n": 1}), \
         patch("market_calendar.is_regular_session", side_effect=RuntimeError()):
        out = plans.observe("NVDA", {}, "HOLD", 5, "", now=datetime(2026, 11, 30, 15, tzinfo=timezone.utc))
    assert out == {"relation": "FOLLOW", "plan_id": 3, "level_dispersion": {"n": 1}, "session_open": None}


def test_the_verdict_path_reads_the_calendar_not_tasks():
    """session_open comes from market_calendar; observe imports no tasks."""
    src = inspect.getsource(plans.observe)
    assert "is_regular_session" in src and "tasks" not in src


# --- row 7b: downside_scenario's dollar-level noise -------------------------

def _lrow(scenario, down=-10.0):
    return {"expected_return_pct": 20.0, "expected_downside_pct": down,
            "catalyst_date": None, "downside_scenario": scenario}


def test_invalidation_level_noise_is_the_pairwise_median_over_the_median_level():
    """Levels 480 (this verdict), 432, 500: pairwise gaps 48, 20, 68 ->
    median 48; median level 480."""
    parsed = {"expected_return_pct": 20.0, "expected_downside_pct": -10.0,
              "valuation": {"downside_scenario": "$480 if capex slows"}}
    d = _disp(parsed, [_lrow("Falls to $432 (-20%)"), _lrow("$500")])
    assert d["n_invalidation_level"] == 3
    assert d["invalidation_level_noise_frac"] == round(48 / 480, 4)
    # Recorded beside the percent's measure, which is unchanged (all -10: 0)
    assert d["invalidation_noise_frac"] == 0.0
    assert d["revise_within_noise_by_trigger"]["invalidation"] is False


def test_draws_without_a_dollar_level_are_left_out():
    parsed = {"expected_return_pct": 20.0, "valuation": {"downside_scenario": "a 15% drop"}}
    d = _disp(parsed, [_lrow("$40 billion writedown"), _lrow("$100"), _lrow(None), _lrow(110)])
    # "a 15% drop", "$40 billion" and None parse to no level, as plan_from_verdict reads them
    assert d["n_invalidation_level"] == 2
    assert d["invalidation_level_noise_frac"] == round(10 / 105, 4)


def test_under_two_levels_is_null_and_no_level_is_recorded():
    parsed = {"expected_return_pct": 20.0, "valuation": {"downside_scenario": "$480"}}
    d = _disp(parsed, [_lrow("n/a")])
    assert d["n_invalidation_level"] == 1 and d["invalidation_level_noise_frac"] is None
    assert not any(isinstance(v, float) and v >= 100 for v in d.values())   # no dollar level in the record


def test_the_read_returns_the_downside_scenario_text():
    import inspect
    import db
    src = inspect.getsource(db.get_recent_verdict_levels)
    assert "'valuation'->>'downside_scenario'" in src and '"downside_scenario": ds' in src
