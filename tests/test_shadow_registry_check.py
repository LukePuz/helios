"""scripts/shadow_registry_check.py on fake rows: counts since the load date
and in the last sessions, the newest row, the switch as loaded, the silent,
alarm and no-trigger flags by expect_rows, and the read-only transaction.
No DB."""
import importlib.util
import json
import os
import types
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "scripts", "shadow_registry_check.py")
_spec = importlib.util.spec_from_file_location("shadow_registry_check", _PATH)
src = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(src)

NY = ZoneInfo("America/New_York")
LOAD = datetime(2026, 11, 23, 19, 0, tzinfo=NY)
# Fri 2026-12-04 12:00 ET: the last 5 sessions are Mon 11-30 .. Fri 12-04.
NOW = datetime(2026, 12, 4, 17, 0, tzinfo=timezone.utc)


def _et(y, m, d, h=12):
    return datetime(y, m, d, h, tzinfo=NY).astimezone(timezone.utc)


def _cfg(**kw):
    return types.SimpleNamespace(**kw)


ALL_ON = {st["switch"]: True for st in src.STAGES if st["switch"]}
BY_STAGE = {st["stage"]: st for st in src.STAGES}
# The registry's stage count. A batch that adds a stage edits this line and
# the two "of N stages" texts in test_text_marks_* (with len(always) when an
# "always" stage is added).
EXPECTED_STAGES = 76   # +held_own_name (audit 2026-12-08 11:23 #4)


# ── sessions and dates ──────────────────────────────────────────────────────

def test_window_is_the_last_five_sessions_including_today():
    sessions, start = src.session_window(NOW)
    assert sessions == [date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2),
                        date(2026, 12, 3), date(2026, 12, 4)]
    assert start == datetime(2026, 11, 28, 0, 0, tzinfo=NY).astimezone(timezone.utc)


def test_window_skips_the_thanksgiving_holiday_and_weekend():
    sat = datetime(2026, 11, 28, 15, 0, tzinfo=timezone.utc)
    sessions, _ = src.session_window(sat)
    assert date(2026, 11, 26) not in sessions and sessions[-1] == date(2026, 11, 27)
    assert len(sessions) == 5


def test_parse_load():
    assert src.parse_load(None) == datetime(2026, 11, 23, 0, 0, tzinfo=NY)
    assert src.parse_load("2026-11-23 19:23") == datetime(2026, 11, 23, 19, 23, tzinfo=NY)


# ── switches ────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("value,records,shown", [
    (True, True, "True"), (False, False, "False"), ("shadow", True, "shadow"),
    ("enforce", True, "enforce"), ("off", False, "off"), ("OFF", False, "OFF")])
def test_switch_state(value, records, shown):
    assert src.switch_state(_cfg(X=value), "X") == {"value": shown, "records": records}


def test_switch_absent_from_this_clone_is_not_recording():
    assert src.switch_state(_cfg(), "X") == {"value": "absent", "records": False}


def test_no_switch_records():
    assert src.switch_state(_cfg(), None) == {"value": "no switch", "records": True}


def test_no_switch_with_its_writer_absent_is_not_recording():
    assert src.switch_state(_cfg(), None, False) == {"value": "absent", "records": False}


def test_writer_present(tmp_path):
    (tmp_path / "tasks.py").write_text('db.log_activity_direct("fundamentals_changes", "")\n')
    assert src.writer_present(str(tmp_path), ("tasks.py", '"fundamentals_changes"')) is True
    assert src.writer_present(str(tmp_path), ("tasks.py", '"feed_drops"')) is False
    assert src.writer_present(str(tmp_path), ("missing.py", '"x"')) is False
    assert src.writer_present(str(tmp_path), None) is True


def test_every_named_writer_is_in_this_clone():
    root = os.path.dirname(os.path.dirname(_PATH))
    for st in src.STAGES:
        if st["switch"] is None:
            assert st.get("writer"), st["stage"]
            assert src.writer_present(root, st["writer"]), st["stage"]
        else:
            assert "writer" not in st, st["stage"]


def test_a_clone_without_the_writer_is_not_silent(tmp_path):
    _, start = src.session_window(NOW)
    lines = src.build({"fundamentals_changes": _NONE}, _cfg(**ALL_ON), LOAD, start,
                      str(tmp_path))
    ln = next(x for x in lines if x["stage"] == "fundamentals_changes")
    assert ln["switch_value"] == "absent"
    assert ln["records"] is False
    assert ln["silent"] is False
    text = src.render_text(lines, _meta())
    assert "no switch, writer absent (not recording)" in text


# ── counting ────────────────────────────────────────────────────────────────

def _one(stage_name, per_source, cfg=None, trigger=None):
    _, start = src.session_window(NOW)
    results = {stage_name: per_source}
    if trigger is not None:
        results[src.TRIGGERS_KEY] = {stage_name: trigger}
    lines = src.build(results, cfg or _cfg(**ALL_ON), LOAD, start)
    return next(ln for ln in lines if ln["stage"] == stage_name)


_NONE = [{"times": [], "newest": None}]


def test_counts_since_load_and_in_the_last_sessions():
    times = [_et(2026, 11, 23, 18), _et(2026, 11, 24), _et(2026, 11, 27),
             _et(2026, 11, 30), _et(2026, 12, 4, 10)]
    ln = _one("add_lot_r", [{"times": times, "newest": times[-1]}])
    assert ln["rows_since_load"] == 4            # the 18:00 row predates the 19:00 load
    assert ln["rows_last_sessions"] == 2         # 11-30 and 12-04
    assert ln["newest"] == "2026-12-04T10:00-05:00"
    assert ln["silent"] is False and ln["records"] is True


def test_weekend_rows_before_the_first_session_count_toward_it():
    sat = _et(2026, 11, 28)
    ln = _one("add_lot_r", [{"times": [sat], "newest": sat}])
    assert ln["rows_last_sessions"] == 1


def test_always_stage_switch_on_and_no_row_in_the_sessions_is_silent():
    assert BY_STAGE["story_dedup"]["expect_rows"] == "always"
    old = _et(2026, 11, 24)
    ln = _one("story_dedup", [{"times": [old], "newest": old}])
    assert ln["rows_since_load"] == 1 and ln["rows_last_sessions"] == 0
    assert ln["silent"] is True
    assert ln["alarm"] is False
    assert ln["no_trigger_yet"] is False


def test_always_stage_with_no_switch_is_silent_without_rows():
    assert BY_STAGE["fundamentals_changes"]["switch"] is None
    ln = _one("fundamentals_changes", _NONE)
    assert ln["switch_value"] == "no switch"
    assert ln["records"] is True
    assert ln["silent"] is True


# ── conditional and alarm stages ────────────────────────────────────────────

def test_conditional_stage_with_no_trigger_rows_is_not_silent():
    assert BY_STAGE["book_heat"]["expect_rows"] == "conditional"
    ln = _one("book_heat", _NONE, trigger=[])
    assert ln["silent"] is False
    assert ln["no_trigger_yet"] is True
    assert ln["trigger_rows"] == 0


def test_conditional_stage_whose_trigger_fired_without_its_rows_is_silent():
    ln = _one("book_heat", _NONE, trigger=[_et(2026, 12, 2)])
    assert ln["trigger_rows"] == 1
    assert ln["silent"] is True
    assert ln["no_trigger_yet"] is False


def test_conditional_trigger_before_the_span_does_not_count():
    # The span is max(load, first session): 11-24's approval predates 11-28 00:00 ET.
    ln = _one("book_heat", _NONE, trigger=[_et(2026, 11, 24)])
    assert ln["trigger_rows"] == 0
    assert ln["silent"] is False
    assert ln["no_trigger_yet"] is True


def test_conditional_stage_with_its_own_row_after_the_trigger_is_not_silent():
    t = _et(2026, 12, 2, 13)
    ln = _one("book_heat", [{"times": [t], "newest": t}], trigger=[_et(2026, 12, 2)])
    assert ln["silent"] is False
    assert ln["no_trigger_yet"] is False


def test_conditional_stage_switched_off_is_not_silent_when_triggered():
    cfg = _cfg(**{**ALL_ON, "BOOK_HEAT_SHADOW_ENABLED": False})
    ln = _one("book_heat", _NONE, cfg, trigger=[_et(2026, 12, 2)])
    assert ln["silent"] is False


def test_conditional_stage_without_a_named_trigger_is_never_silent():
    assert "trigger" not in BY_STAGE["earnings_event_record"]
    ln = _one("earnings_event_record", _NONE, trigger=[_et(2026, 12, 2)])
    assert ln["trigger_rows"] is None           # an unnamed trigger is not read
    assert ln["silent"] is False
    assert ln["no_trigger_yet"] is True


def test_alarm_stage_with_no_rows_is_quiet():
    assert BY_STAGE["hwm_guard"]["expect_rows"] == "alarm"
    ln = _one("hwm_guard", _NONE)
    assert ln["silent"] is False
    assert ln["alarm"] is False
    assert ln["no_trigger_yet"] is False


def test_alarm_stage_with_a_row_in_the_sessions_is_flagged():
    t = _et(2026, 12, 3)
    ln = _one("risk_subcheck_fail", [{"times": [t], "newest": t}])
    assert ln["alarm"] is True
    assert ln["silent"] is False


def test_alarm_stage_row_before_the_sessions_is_not_flagged():
    t = _et(2026, 11, 24)
    ln = _one("hwm_guard", [{"times": [t], "newest": t}])
    assert ln["rows_since_load"] == 1
    assert ln["alarm"] is False


def test_switch_off_with_no_rows_is_not_silent():
    cfg = _cfg(**{**ALL_ON, "VERDICT_VOTE_SHADOW_ENABLED": False})
    ln = _one("verdict_vote_shadow", [{"times": [], "newest": None}], cfg)
    assert ln["records"] is False and ln["silent"] is False and ln["newest"] is None


def test_absent_switch_with_no_rows_is_not_silent():
    cfg = _cfg(**{k: v for k, v in ALL_ON.items() if k != "STOP_GUARD_MODE"})
    ln = _one("stop_above_market_guard", [{"times": [], "newest": None}], cfg)
    assert ln["switch_value"] == "absent" and ln["silent"] is False


def test_two_sources_are_summed_and_the_newest_is_the_later():
    a, b = _et(2026, 12, 1), _et(2026, 12, 3)
    ln = _one("recheck_contradiction", [{"times": [a], "newest": a},
                                        {"times": [b, b], "newest": b}])
    assert ln["rows_since_load"] == 3 and ln["rows_last_sessions"] == 3
    assert ln["newest"].startswith("2026-12-03")


def test_naive_times_are_utc():
    naive = datetime(2026, 12, 1, 17, 0)        # 12:00 ET
    ln = _one("add_lot_r", [{"times": [naive], "newest": naive}])
    assert ln["rows_last_sessions"] == 1 and ln["newest"] == "2026-12-01T12:00-05:00"


def test_a_failed_read_is_shown_not_counted():
    _, start = src.session_window(NOW)
    lines = src.build({"add_lot_r": RuntimeError("timeout")}, _cfg(**ALL_ON), LOAD, start)
    by = {ln["stage"]: ln for ln in lines}
    assert by["add_lot_r"]["read_error"] == "RuntimeError" and by["add_lot_r"]["silent"] is None
    assert by["book_heat"]["read_error"] == "not read"
    assert by["book_heat"]["alarm"] is None
    assert len(lines) == len(src.STAGES)


def test_every_batch_card_is_listed_once():
    names = [st["stage"] for st in src.STAGES]
    assert len(names) == len(set(names)) == EXPECTED_STAGES
    assert {st["card"] for st in src.STAGES} >= {"held-exit candidates", "book heat",
                                                 "above-market stop guard",
                                                 "self-consistency vote on routed entries",
                                                 "book overnight gap risk",
                                                 "quote a market order was sent on",
                                                 "same-day consensus on OPEN/ADD routing",
                                                 "forward closes after non-routed verdicts",
                                                 "per-source data health",
                                                 "fresh read before a reconcile trim",
                                                 "story clusters of event verdicts",
                                                 "held-override item tied to the ticker by the 7B",
                                                 "held-override with wider tone words (record only; "
                                                 "the live tone lists, TONE_SHA, are sample-affecting)",
                                                 "held position's run of stale-catalyst verdicts",
                                                 "same title screened for another ticker (record only)",
                                                 "Yahoo 1-minute bar beside a stale brief price",
                                                 "buy sized on a stale price that passed the drift guard",
                                                 "earnings calendar: checked per ticker, and the result",
                                                 "Yahoo 1-minute bar beside a stale-sized buy"}


def test_unrouted_verdict_forwards_is_conditional_with_no_trigger():
    """Its rows come only from the nightly check, 5 sessions or more after a
    verdict, so no trigger row makes it due."""
    import agents.crew as crew
    st = {s["stage"]: s for s in src.STAGES}[crew._UVF_STAGE]
    assert st["switch"] == "UNROUTED_VERDICT_FORWARD_SHADOW_ENABLED"
    assert st["expect_rows"] == "conditional"
    assert "trigger" not in st
    assert st["sources"] == (src._stage(crew._UVF_STAGE),)


def test_source_health_is_always_with_its_switch():
    """One row per digest day (send_daily_digest, Mon-Fri), so a session
    without one is silent."""
    from ingestion import source_health
    st = {s["stage"]: s for s in src.STAGES}[source_health.STAGE]
    assert st["switch"] == "SOURCE_HEALTH_RECORD_ENABLED"
    assert st["expect_rows"] == "always"
    assert st["sources"] == (src._stage(source_health.STAGE),)


def test_reconcile_trim_fresh_check_is_conditional_with_no_trigger():
    """Rows come only when a reconcile trim sent a cancel and the fresh read
    disagreed with the count it sized from, or failed; no other stage marks
    those trims, so no trigger row makes it due and silence is normal."""
    st = {s["stage"]: s for s in src.STAGES}["reconcile_trim_fresh_check"]
    assert st["switch"] == "RECONCILE_TRIM_FRESH_CHECK_MODE"
    assert st["expect_rows"] == "conditional"
    assert "trigger" not in st
    assert st["sources"] == (src._stage("reconcile_trim_fresh_check"),)


def test_story_cluster_is_always_on_the_event_verdicts_story_dedup():
    """story_cluster sits inside story_dedup on every event verdict while
    both switches are on, like story_dedup_event_cluster."""
    st = {s["stage"]: s for s in src.STAGES}["story_cluster"]
    assert st["switch"] == "STORY_CLUSTER_SHADOW_ENABLED"
    assert st["expect_rows"] == "always"
    assert st["sources"] == ((src._SIG, "provenance->'trigger'->'story_dedup' ? 'story_cluster'"),)


def test_overlap_cluster_is_always_on_the_event_verdicts_story_dedup():
    """overlap_cluster sits beside event_cluster in story_dedup on every
    event verdict while the story-dedup switch is on."""
    st = {s["stage"]: s for s in src.STAGES}["story_dedup_overlap_cluster"]
    assert st["switch"] == "STORY_DEDUP_SHADOW_ENABLED"
    assert st["expect_rows"] == "always"
    assert st["sources"] == ((src._SIG, "provenance->'trigger'->'story_dedup' ? 'overlap_cluster'"),)


def test_downside_anchor_is_always_on_the_verdict_decision():
    """downside_anchor sits beside target_anchor on every analyst verdict's
    decision while its switch is on."""
    st = {s["stage"]: s for s in src.STAGES}["downside_anchor"]
    assert st["switch"] == "DOWNSIDE_ANCHOR_RECORD_ENABLED"
    assert st["expect_rows"] == "always"
    assert st["sources"] == ((src._SIG, "decision ? 'downside_anchor'"),)


def test_filing_lag_tag_is_always_on_the_screen_provenance():
    """filing_lag_tag is on every screen's provenance (no switch); its
    writer token is in the screener."""
    st = {s["stage"]: s for s in src.STAGES}["filing_lag_tag"]
    assert st["switch"] is None and st["expect_rows"] == "always"
    assert st["writer"] == ("agents/screener.py", '"filing_lag_tag"')
    assert st["sources"] == ((src._SIG, "provenance ? 'filing_lag_tag'"),)
    with open(os.path.join(src.ROOT, "agents", "screener.py")) as f:
        assert '"filing_lag_tag"' in f.read()


def test_adverse_vs_plan_is_on_held_event_verdicts():
    """adverse_vs_plan is on a held event verdict's plan observation (no
    switch); its trigger is those verdicts and its writer token is in the
    analyst."""
    st = {s["stage"]: s for s in src.STAGES}["adverse_vs_plan"]
    assert st["switch"] is None and st["expect_rows"] == "conditional"
    assert st["writer"] == ("agents/analyst.py", '"adverse_vs_plan"')
    assert st["trigger"] == (src._SIG, "provenance->'trigger'->>'path' = 'event' "
                                       "AND provenance->'plan'->>'held' = 'true'")
    assert st["sources"] == ((src._SIG, "provenance->'plan' ? 'adverse_vs_plan'"),)
    with open(os.path.join(src.ROOT, "agents", "analyst.py")) as f:
        assert '"adverse_vs_plan"' in f.read()


def test_price_predates_event_is_always_on_the_event_trigger():
    """price_predates_event_h is on every event verdict's trigger (no
    switch); its writer token is in crew."""
    st = {s["stage"]: s for s in src.STAGES}["price_predates_event"]
    assert st["switch"] is None and st["expect_rows"] == "always"
    assert st["writer"] == ("agents/crew.py", '"price_predates_event_h"')
    assert st["sources"] == ((src._SIG, "provenance->'trigger' ? 'price_predates_event_h'"),)
    with open(os.path.join(src.ROOT, "agents", "crew.py")) as f:
        assert '"price_predates_event_h"' in f.read()


def test_gate_route_is_always_on_the_72b_verdict_rows():
    """gate_route is on every 72B verdict row's decision while its switch is
    on, whatever the action."""
    st = {s["stage"]: s for s in src.STAGES}["gate_route"]
    assert st["switch"] == "GATE_ROUTE_SHADOW_ENABLED"
    assert st["expect_rows"] == "always"
    assert st["sources"] == ((src._SIG, "jsonb_typeof(decision->'gate_route') = 'object'"),)


def test_tone_wider_is_conditional_on_held_screened_out_rows():
    """would_override_wider_tone is on a held name's SCREENED_OUT row whose
    override didn't fire, so a held SCREENED_OUT row makes it due (an
    override-skipped row also carries it)."""
    st = {s["stage"]: s for s in src.STAGES}["tone_wider"]
    assert st["switch"] == "TONE_WIDER_SHADOW_ENABLED"
    # The live tone lists route the held-negative override (audit 2026-11-26
    # 18:53 #2), so the card names TONE_SHA as sample-affecting.
    assert "TONE_SHA" in st["card"] and "sample-affecting" in st["card"]
    assert st["expect_rows"] == "conditional"
    assert st["trigger"] == (src._SIG, "signal = 'SCREENED_OUT' AND provenance->>'held' = 'true'")
    assert st["sources"] == (
        (src._SIG, "jsonb_typeof(provenance->'would_override_wider_tone') = 'object'"),)


def test_stale_catalyst_streak_is_conditional_on_held_verdict_rows():
    """decision.stale_catalyst_streak is on a held name's verdict row; a held
    review always is one, so its rows make the stage due."""
    st = {s["stage"]: s for s in src.STAGES}["stale_catalyst_streak"]
    assert st["switch"] == "STALE_CATALYST_STREAK_ENABLED"
    assert st["expect_rows"] == "conditional"
    assert st["trigger"] == (src._SIG, "decision ? 'model_output' AND decision->>'held_review' = 'true'")
    assert st["sources"] == (
        (src._SIG, "jsonb_typeof(decision->'stale_catalyst_streak') = 'object'"),)


def test_title_xticker_is_always_on_screener_rows():
    """provenance.title_xticker is on every screener row with a title while
    its switch is on, and screens run every session."""
    st = {s["stage"]: s for s in src.STAGES}["title_xticker"]
    assert st["switch"] == "TITLE_XTICKER_SHADOW_ENABLED"
    assert st["expect_rows"] == "always"
    assert st["sources"] == ((src._SIG, "jsonb_typeof(provenance->'title_xticker') = 'object'"),)


def test_every_switch_is_in_config():
    import config
    for st in src.STAGES:
        if st["switch"] is not None:
            assert hasattr(config, st["switch"]), st["switch"]


def test_every_stage_has_a_known_expect_and_readable_sources():
    for st in src.STAGES:
        assert st["expect_rows"] in src.EXPECT, st["stage"]
        for table, _ in st["sources"]:
            assert table in src._SQL_BASE, st["stage"]
        if "trigger" in st:
            assert st["expect_rows"] == "conditional", st["stage"]
            assert st["trigger"][0] in src._SQL_BASE, st["stage"]


def test_alarm_stages_match_batch_verify():
    path = os.path.join(os.path.dirname(_PATH), "batch_verify.py")
    spec = importlib.util.spec_from_file_location("batch_verify_for_registry", path)
    bv = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bv)
    alarm = {st["stage"] for st in src.STAGES if st["expect_rows"] == "alarm"}
    assert alarm == set(bv.ALARM_STAGES)


# ── output ──────────────────────────────────────────────────────────────────

def _meta():
    sessions, start = src.session_window(NOW)
    return {"env": "paper", "clone": "abc1234", "generated": "2026-12-04T12:00-05:00",
            "load": LOAD.isoformat(timespec="minutes"),
            "sessions": [d.isoformat() for d in sessions],
            "window_start": start.astimezone(NY).isoformat(timespec="minutes")}


def test_text_marks_silent_and_not_recording():
    _, start = src.session_window(NOW)
    cfg = _cfg(**{**ALL_ON, "VERDICT_VOTE_SHADOW_ENABLED": False})
    results = {st["stage"]: [{"times": [], "newest": None}] for st in src.STAGES}
    lines = src.build(results, cfg, LOAD, start)
    text = src.render_text(lines, _meta())
    assert "VERDICT_VOTE_SHADOW_ENABLED=False (not recording)" in text
    always = [st["stage"] for st in src.STAGES if st["expect_rows"] == "always"]
    assert len(always) == 21
    assert f"{len(always)} silent, 0 alarm of 76 stages." in text
    assert "no trigger yet" in text
    assert "no switch" in text
    assert "$" not in text


def test_text_marks_alarm_and_a_triggered_silent_stage():
    _, start = src.session_window(NOW)
    t = _et(2026, 12, 3)
    results = {st["stage"]: [{"times": [t], "newest": t}] for st in src.STAGES}
    results["hwm_guard"] = [{"times": [t], "newest": t}]
    results["book_heat"] = _NONE
    results[src.TRIGGERS_KEY] = {"book_heat": [t]}
    lines = src.build(results, _cfg(**ALL_ON), LOAD, start)
    text = src.render_text(lines, _meta())
    by = {ln["stage"]: ln for ln in lines}
    assert by["book_heat"]["silent"] is True
    assert by["hwm_guard"]["alarm"] is True
    assert by["risk_subcheck_fail"]["alarm"] is True
    assert by["stop_above_market_guard"]["alarm"] is True
    assert "1 silent, 3 alarm of 76 stages." in text


def test_json_is_serialisable():
    _, start = src.session_window(NOW)
    t = _et(2026, 12, 2)
    lines = src.build({"add_lot_r": [{"times": [t], "newest": t}]}, _cfg(**ALL_ON), LOAD, start)
    json.dumps({"meta": _meta(), "stages": lines})


# ── the read ────────────────────────────────────────────────────────────────

class _Cur:
    def __init__(self, conn):
        self.conn = conn
        self._last = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, args=None):
        self.conn.sql.append(sql)
        if self.conn.fail_on and self.conn.fail_on in sql:
            raise RuntimeError("statement timeout")
        self._last = sql

    def fetchall(self):
        return [(t,) for t in self.conn.rows.get(self._key(), [])]

    def fetchone(self):
        rows = self.conn.rows.get(self._key(), [])
        return (max(rows) if rows else None,)

    def _key(self):
        for k in self.conn.rows:
            if k in self._last:
                return k
        return None


class _Conn:
    def __init__(self, rows=None, fail_on=None):
        self.rows, self.fail_on, self.sql, self.rolled_back = rows or {}, fail_on, [], False

    def cursor(self):
        return _Cur(self)

    def rollback(self):
        self.rolled_back = True

    def commit(self):
        raise AssertionError("never commits")


def test_fetch_is_read_only_and_rolled_back():
    t = _et(2026, 12, 2)
    conn = _Conn(rows={"stage = 'add_lot_r'": [t]})
    out = src.fetch(conn, "paper", LOAD)
    assert conn.sql[0] == "SET TRANSACTION READ ONLY" and "statement_timeout" in conn.sql[1]
    assert conn.rolled_back
    assert out["add_lot_r"] == [{"times": [t], "newest": t}]
    assert all(s.lstrip().upper().startswith(("SELECT", "SET")) for s in conn.sql)
    assert len(out) == len(src.STAGES) + 1          # plus the triggers


def test_fetch_reads_each_trigger_once_and_hands_it_to_every_stage():
    t = _et(2026, 12, 2)
    conn = _Conn(rows={"action IN ('OPEN', 'ADD')": [t]})
    out = src.fetch(conn, "paper", LOAD)
    users = [st["stage"] for st in src.STAGES if st.get("trigger") == src._BUY_APPROVALS]
    assert len(users) >= 2
    for name in users:
        assert out[src.TRIGGERS_KEY][name] == [t]
    assert sum(1 for s in conn.sql if "action IN ('OPEN', 'ADD')" in s) == 1
    assert set(out[src.TRIGGERS_KEY]) == {st["stage"] for st in src.STAGES if st.get("trigger")}


def test_fetch_env_filters():
    conn = _Conn()
    src.fetch(conn, "paper", LOAD)
    sig = [s for s in conn.sql if "FROM signals" in s]
    apr = [s for s in conn.sql if "FROM pending_approvals" in s]
    act = [s for s in conn.sql if "FROM activity_feed" in s]
    ords = [s for s in conn.sql if "FROM orders" in s]
    trd = [s for s in conn.sql if "FROM trades" in s]
    assert ords and all("trading_env = %(env)s" in s for s in ords)
    assert trd and all("trading_env = %(env)s" in s for s in trd)
    assert sig and all("trading_env = %(env)s" in s for s in sig)
    assert apr and all("is_test" in s and "trading_env = %(env)s" in s for s in apr)
    assert act and all("extra_json->>'env'" in s for s in act)


def test_a_failed_statement_stops_the_reads_and_still_rolls_back():
    conn = _Conn(fail_on="risk_json ? 'rr_vs_stop'")
    out = src.fetch(conn, "paper", LOAD)
    assert isinstance(out["rr_vs_stop"], RuntimeError)
    assert "book_heat" not in out and conn.rolled_back


def test_main_refuses_another_port(monkeypatch, capsys):
    monkeypatch.setenv("SUPABASE_PORT", "5432")
    assert src.main([]) == 2
    assert "6543" in capsys.readouterr().err


def test_brief_price_yahoo_is_conditional_on_stale_daily_fallback_briefs():
    """A brief_price_yahoo activity row is written (by an ops task) only for
    an event verdict whose brief price was the stale daily-bar fallback in
    regular hours; those verdicts are its trigger."""
    st = {s["stage"]: s for s in src.STAGES}["brief_price_yahoo"]
    assert st["switch"] == "BRIEF_PRICE_YAHOO_SHADOW_ENABLED"
    assert st["expect_rows"] == "conditional"
    assert st["trigger"][0] == src._SIG
    assert "'daily_fallback'" in st["trigger"][1] and "brief_price_is_stale" in st["trigger"][1]
    assert st["trigger"][1].endswith("AND " + src._et_session_sql(src._BRIEF_BUILT_ET))
    assert st["sources"] == ((src._ACT, "stage = 'brief_price_yahoo'"),)


def test_the_session_sql_follows_market_calendar():
    """brief_price_yahoo's writer gates on is_market_hours, so its trigger
    leaves out NYSE holidays and the 13:00-16:00 part of an early close."""
    import re
    import market_calendar as mc
    sql = src._et_session_sql("T")
    assert sql.startswith("extract(isodow from T) < 6 AND (T)::date NOT IN (")
    hol = re.search(r"NOT IN \(([^)]*)\)", sql).group(1)
    assert hol == ", ".join(f"'{d.isoformat()}'" for d in sorted(mc.NYSE_HOLIDAYS))
    early = re.search(r"CASE WHEN \(T\)::date IN \(([^)]*)\)", sql).group(1)
    assert early == ", ".join(f"'{d.isoformat()}'" for d in sorted(mc.NYSE_EARLY_CLOSES))
    assert "'2026-11-26'" in hol and "'2026-11-27'" in early
    assert sql.endswith("AND (T)::time BETWEEN '09:30' AND (CASE WHEN (T)::date IN ("
                        + early + ") THEN '13:00' ELSE '16:00' END)::time")
    assert "%" not in sql            # formatted into SQL run with %(env)s params


def test_stale_sizing_drift_is_conditional_with_no_trigger():
    """An activity row only for a stale-sized BUY that passed the drift
    guard; most such approvals stop earlier, so no trigger is named."""
    st = {s["stage"]: s for s in src.STAGES}["stale_sizing_drift"]
    assert st["switch"] == "STALE_SIZING_DRIFT_SHADOW_ENABLED"
    assert st["expect_rows"] == "conditional" and "trigger" not in st
    assert st["sources"] == ((src._ACT, "stage = 'stale_sizing_drift'"),)


def test_earnings_calendar_check_is_always_one_row_per_refresh():
    """One activity row per earnings calendar refresh, which runs every
    weekday: rows every session while the switch records."""
    st = {s["stage"]: s for s in src.STAGES}["earnings_calendar_check"]
    assert st["switch"] == "EARNINGS_CHECK_RECORD_ENABLED"
    assert st["expect_rows"] == "always" and "trigger" not in st
    assert st["sources"] == ((src._ACT, "stage = 'earnings_calendar_check'"),)


def test_plan_keys_stages_are_conditional_on_their_writers_rows():
    """exit_frame_plan: on every position_exit_frame row (tasks.
    _exit_frame_plan_keys), so its trigger is those rows; plan_revise_fill: on
    the plan observation of a REVISE verdict (agents/plans.py
    _revise_execution_record), so its trigger is REVISE verdicts. One switch."""
    by = {s["stage"]: s for s in src.STAGES}
    frame, revise = by["exit_frame_plan"], by["plan_revise_fill"]
    assert frame["switch"] == "PLAN_KEYS_RECORD_ENABLED"
    assert revise["switch"] == "PLAN_KEYS_RECORD_ENABLED"
    assert frame["expect_rows"] == "conditional"
    assert revise["expect_rows"] == "conditional"
    assert frame["trigger"] == src._stage("position_exit_frame")
    assert frame["sources"] == ((src._ACT, "stage = 'position_exit_frame' AND extra_json ? 'plan_read'"),)
    assert revise["trigger"] == (src._SIG, "provenance->'plan'->>'relation' = 'REVISE'")
    assert revise["sources"] == ((src._SIG, "provenance->'plan' ? 'revise_fill_check'"),)
    assert frame["card"] == revise["card"]


# ── triggers for the late-fill and broker-sell stages; the guard as an alarm ──

def _source(name):
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    return open(os.path.join(root, name)).read()


def _like_prefixes(cond):
    """The LIKE patterns of a trigger condition, with the %% escapes undone."""
    import re
    return [m.replace("%%", "%") for m in re.findall(r"LIKE '([^']*)'", cond)]


def test_the_late_buy_fill_trigger_is_reconciles_late_fill_reason():
    """tasks._late_fill_reason writes "<intent> Late-fill reconciled (<why>)";
    the trade_pending case whose stop work was already done ("filled within
    the wait, the trade row failed") skips _book_late_fill, so its writers."""
    st = BY_STAGE["late_fill_expect"]
    assert st["expect_rows"] == "conditional" and st["trigger"][0] == src._TRD
    cond = st["trigger"][1]
    assert cond.startswith("side = 'BUY' AND ")
    tasks_src = _source("tasks.py")
    assert 'return f"{intent + \' \' if intent else \'\'}Late-fill reconciled ({why})"' in tasks_src
    assert _like_prefixes(cond) == ["%Late-fill reconciled (%",
                                    "%(filled within the wait, the trade row failed)"]
    assert '"filled within the wait, the trade row failed" if stop_done' in tasks_src


def test_the_late_held_trigger_is_a_late_open_fill_with_a_stored_held_count():
    st = BY_STAGE["late_fill_held_before"]
    assert st["expect_rows"] == "conditional" and st["trigger"][0] == src._TRD
    cond = st["trigger"][1]
    assert cond.startswith(src._LATE_BUY_FILLS_COND + " AND ")
    assert ("order_row_id IN (SELECT id FROM orders WHERE intent = 'OPEN' "
            "AND held_before_qty IS NOT NULL)") in cond
    assert "if stored is None:\n        return None" in _source("tasks.py")


def test_the_broker_sell_trigger_is_reconciles_unplaced_sell_trade_rows():
    """The two reconcile trade reasons for a SELL the bot did not place, as
    exact prefixes of the writer's strings: a reworded reason fails here."""
    st = BY_STAGE["broker_sell_seen"]
    assert st["expect_rows"] == "conditional" and st["trigger"][0] == src._TRD
    cond = st["trigger"][1]
    assert cond.startswith("side = 'SELL' AND (")
    import ast
    literals = []      # every string literal in tasks.py; an f-string up to its first field
    for node in ast.walk(ast.parse(_source("tasks.py"))):
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            literals.append(node.value)
        elif isinstance(node, ast.JoinedStr):
            head = ""
            for part in node.values:
                if not (isinstance(part, ast.Constant) and isinstance(part.value, str)):
                    break
                head += part.value
            literals.append(head)
    prefixes = _like_prefixes(cond)
    assert len(prefixes) == 2
    for p in prefixes:
        assert p.endswith("%") and "%" not in p[:-1], p
        assert any(lit.startswith(p[:-1]) for lit in literals), p
    assert prefixes[0].startswith("Reconciled exit — position closed at the broker")
    assert prefixes[1].startswith("Partial exit: a SELL the bot did not place")


def test_the_trigger_sql_escapes_its_percent_signs():
    """The conditions are formatted into SQL run with %(env)s params, so a
    literal % is written %%."""
    import re
    for name in ("late_fill_expect", "late_fill_held_before", "broker_sell_seen"):
        cond = BY_STAGE[name]["trigger"][1]
        assert not re.search(r"(?<!%)%(?![%(])", cond), name


def test_the_stop_guard_is_an_alarm_with_no_trigger():
    st = BY_STAGE["stop_above_market_guard"]
    assert st["expect_rows"] == "alarm" and "trigger" not in st
    assert st["switch"] == "STOP_GUARD_MODE"
    ln = _one("stop_above_market_guard", _NONE)
    assert ln["alarm"] is False and ln["silent"] is False
    t = _et(2026, 12, 2)
    ln = _one("stop_above_market_guard", [{"times": [t], "newest": t}])
    assert ln["alarm"] is True


@pytest.mark.parametrize("stage", ["late_fill_expect", "late_fill_held_before", "broker_sell_seen"])
def test_a_named_trigger_with_no_stage_row_is_silent(stage):
    ln = _one(stage, _NONE, trigger=[_et(2026, 12, 2)])
    assert ln["trigger_rows"] == 1 and ln["silent"] is True
    ln = _one(stage, _NONE, trigger=[])
    assert ln["silent"] is False and ln["no_trigger_yet"] is True


def test_no_stage_is_added():
    """The late-fill, broker-sell and guard changes add no stage: the count
    is the module's EXPECTED_STAGES, not a separate literal."""
    assert len(src.STAGES) == EXPECTED_STAGES


def test_screen_lane_is_conditional_with_no_trigger_on_its_switch():
    st = {s["stage"]: s for s in src.STAGES}["screen_lane"]
    assert st["switch"] == "SCREEN_HELD_PRIORITY_ENABLED"
    assert st["expect_rows"] == "conditional" and "trigger" not in st
    assert st["sources"] == (src._stage("screen_lane"),)
