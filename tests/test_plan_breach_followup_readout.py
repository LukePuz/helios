"""scripts/plan_breach_followup_readout.py on fixture plans, bars and
verdicts (no DB): crossing detection, next-3 selection after the crossing
time, REVISE detection, the new plan's invalidation %, the story-key
comparison, fewer than 3 follow-ups, no crossing, and the markdown (no
prices, header note, read-only fetch)."""
import importlib.util
import inspect
import os
import re
from datetime import date, datetime, timedelta, timezone

_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "scripts", "plan_breach_followup_readout.py")
_spec = importlib.util.spec_from_file_location("plan_breach_followup_readout", _PATH)
pbf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pbf)

NY = pbf.NY
UTC = timezone.utc


def _bar(d, low, high=None, close=None):
    return {"date": d, "low": low, "high": high if high is not None else low + 5,
            "close": close if close is not None else low + 2}


def _plan(pid=1, ticker="ABC", inv=90.0, entry=100.0, created=None, closed=None,
          horizon=date(2026, 12, 31), source="analyst"):
    return {"id": pid, "ticker": ticker, "status": "active", "source": source,
            "created_at": created or datetime(2026, 11, 2, 14, 0, tzinfo=UTC),
            "closed_at": closed, "entry_price": entry, "invalidation_price": inv,
            "horizon_end": horizon}


def _v(sid, ts, ticker="ABC", action="HOLD", relation="FOLLOW", new_plan_id=None,
       plan_id=None, price=None, key=None):
    return {"signal_id": sid, "timestamp": ts, "ticker": ticker, "action": action,
            "action_source": "final_action", "relation": relation,
            "new_plan_id": new_plan_id, "plan_id": plan_id, "price": price, "story_key": key}


# Mon 11-02 is the creation day (14:00 UTC = 09:00 ET, before the open, so
# 11-02 is the first full session); 11-04 crosses.
BARS = [_bar(date(2026, 11, 2), 95), _bar(date(2026, 11, 3), 92),
        _bar(date(2026, 11, 4), 89), _bar(date(2026, 11, 5), 85)]


def _et(d, h, m=0):
    return datetime(d.year, d.month, d.day, h, m, tzinfo=NY)


def test_crossing_first_in_force_low_at_or_below():
    c = pbf.find_crossing(_plan(), BARS)
    assert c == {"state": "crossed", "date": date(2026, 11, 4), "index": 2}
    # Low exactly at the level counts.
    c = pbf.find_crossing(_plan(inv=92.0), BARS)
    assert c["date"] == date(2026, 11, 3)


def test_crossing_after_close_is_not_in_force():
    closed = _et(date(2026, 11, 3), 12)
    c = pbf.find_crossing(_plan(closed=closed), BARS)
    assert c["state"] == "not crossed"


def test_no_crossing_and_unscored_states():
    assert pbf.find_crossing(_plan(inv=80.0), BARS)["state"] == "not crossed"
    assert pbf.find_crossing(_plan(inv=100.0), BARS)["state"] == "level past entry at creation"
    assert pbf.find_crossing(_plan(inv=None), BARS)["state"] == "level missing"
    assert pbf.find_crossing(_plan(inv=float("nan")), BARS)["state"] == "non-finite"
    assert pbf.find_crossing(_plan(), [])["state"] == "no sessions yet"
    bad = [_bar(date(2026, 11, 2), float("nan"))] + BARS[1:]
    assert pbf.find_crossing(_plan(), bad)["state"] == "non-finite"
    # Creation after the 11-02 open: that partial session is left out.
    late = _plan(created=_et(date(2026, 11, 4), 10))
    assert pbf.find_crossing(late, BARS) == {"state": "crossed", "date": date(2026, 11, 5),
                                             "index": 0}


def test_next_three_after_crossing_time():
    d = date(2026, 11, 4)
    vs = [_v(1, _et(d, 10)),                     # inside the session: not a follow-up
          _v(2, _et(d, 17)), _v(3, _et(date(2026, 11, 5), 9)),
          _v(5, _et(date(2026, 11, 5), 11)), _v(4, _et(date(2026, 11, 5), 11)),
          _v(6, _et(date(2026, 11, 6), 11)),
          _v(7, _et(d, 18), ticker="XYZ")]       # other ticker
    at = pbf.crossing_time(d, "close")
    assert [v["signal_id"] for v in pbf.next_verdicts(vs, "ABC", at)] == [2, 3, 4]
    at_open = pbf.crossing_time(d, "open")
    assert [v["signal_id"] for v in pbf.next_verdicts(vs, "ABC", at_open)] == [1, 2, 3]
    assert pbf.in_session_count(vs, "ABC", d) == 1


def test_fewer_than_three_followups():
    d = date(2026, 11, 4)
    vs = [_v(1, _et(date(2026, 11, 2), 11), relation="NEW_PLAN", plan_id=1, key="k1"),
          _v(2, _et(date(2026, 11, 5), 10))]
    recs = pbf.analyse([_plan()], {"ABC": BARS}, vs, {1: _plan()})
    assert recs[0]["state"] == "crossed" and len(recs[0]["followups"]) == 1
    s = pbf.summary(recs)
    assert s["breached"] == 1 and s["short"] == 1 and s["followups"] == 1
    assert s["distinct"] == 1 and s["creators_with_key"] == 1


def test_revise_detection_and_bucket():
    assert pbf.bucket({"relation": "REVISE", "action": "HOLD"}) == "REVISE"
    assert pbf.bucket({"relation": "FOLLOW", "action": "hold"}) == "HOLD"
    assert pbf.bucket({"relation": "DIVERGE", "action": "EXIT"}) == "EXIT"
    assert pbf.bucket({"relation": "FOLLOW", "action": "TRIM"}) == "TRIM"
    assert pbf.bucket({"relation": "INVALIDATE", "action": "WATCH"}) == "other"
    assert pbf.bucket({"relation": None, "action": None}) == "other"
    assert pbf.created_plan_id({"relation": "REVISE", "new_plan_id": 9, "plan_id": 3}) == 9
    assert pbf.created_plan_id({"relation": "NEW_PLAN", "plan_id": 3}) == 3
    assert pbf.created_plan_id({"relation": "SEEDED", "plan_id": 4}) == 4
    assert pbf.created_plan_id({"relation": "FOLLOW", "plan_id": 3}) is None


def test_inval_pct():
    assert pbf.inval_pct(90, 100) == -10.0
    assert pbf.inval_pct(88.5, 95) == round((88.5 / 95 - 1) * 100, 2)
    for bad in ((None, 100), (90, None), (90, 0), (-1, 100), (float("nan"), 100),
                (90, float("inf"))):
        assert pbf.inval_pct(*bad) is None


def test_story_state():
    assert pbf.story_state("k2", True, "k1") == "new key"
    assert pbf.story_state("k1", True, "k1") == "same key"
    assert pbf.story_state("k2", True, None) == "new key"
    assert pbf.story_state(None, True, "k1") == "no key"
    assert pbf.story_state("", True, "k1") == "no key"
    assert pbf.story_state("k2", False, None) == "creator not found"


def test_analyse_followups_end_to_end():
    d5 = date(2026, 11, 5)
    plans_by_id = {1: _plan(), 2: _plan(pid=2, inv=76.5, entry=84.0), 3: _plan(pid=3, inv=70.0,
                                                                                entry=80.0)}
    vs = [_v(10, _et(date(2026, 11, 2), 11), relation="NEW_PLAN", plan_id=1, key="k1",
             action="OPEN", price=100.0),
          _v(11, _et(d5, 10), action="HOLD", relation="REVISE", new_plan_id=2, price=85.0,
             key="k1"),
          _v(12, _et(d5, 12), action="HOLD", relation="FOLLOW", key="k9"),
          # No verdict price: falls back to the new plan's entry.
          _v(13, _et(d5, 14), action="TRIM", relation="REVISE", new_plan_id=3)]
    recs = pbf.analyse([_plan()], {"ABC": BARS}, vs, plans_by_id)
    r = recs[0]
    assert r["creator_id"] == 10 and r["creator_has_key"]
    f1, f2, f3 = r["followups"]
    assert f1["revise"] and f1["new_plan_id"] == 2 and f1["new_inval_pct"] == -10.0
    assert f1["pct_basis"] == "verdict" and f1["story"] == "same key" and f1["bucket"] == "REVISE"
    assert f1["hours_after"] == 18.0     # 16:00 ET 11-04 to 10:00 ET 11-05
    assert not f2["revise"] and f2["new_plan_id"] is None and f2["new_inval_pct"] is None
    assert f2["story"] == "new key" and f2["bucket"] == "HOLD"
    assert f3["new_inval_pct"] == -12.5 and f3["pct_basis"] == "entry"
    assert f3["story"] == "no key" and f3["bucket"] == "REVISE"
    s = pbf.summary(recs)
    assert s["buckets"] == {"REVISE": 2, "HOLD": 1}
    assert s["stories"] == {"same key": 1, "new key": 1, "no key": 1}


def test_creator_not_found_and_no_crossing_has_no_followups():
    vs = [_v(11, _et(date(2026, 11, 5), 10), key="k3")]
    recs = pbf.analyse([_plan(), _plan(pid=5, inv=50.0)], {"ABC": BARS}, vs, {})
    assert recs[0]["followups"][0]["story"] == "creator not found"
    assert recs[1]["state"] == "not crossed" and recs[1]["followups"] == []
    assert pbf.summary(recs)["breached"] == 1


def test_render_no_prices_and_header():
    d5 = date(2026, 11, 5)
    vs = [_v(11, _et(d5, 10), relation="REVISE", new_plan_id=2, price=85.37)]
    recs = pbf.analyse([_plan(entry=123.45, inv=89.1)], {"ABC": BARS}, vs,
                       {2: _plan(pid=2, inv=76.89, entry=85.37)})
    text = pbf.render(recs, "live", date(2026, 10, 28), date(2026, 12, 6), "close", "abc1234",
                      datetime(2026, 12, 5, 12, tzinfo=UTC), date(2026, 12, 4))
    assert "Engineering diagnostic, not a study result" in text
    assert "1 of 1 (insufficient)" in text
    for price in ("123.45", "89.1", "76.89", "85.37", "$"):
        assert price not in text
    assert not re.search(r"\bshares?\b", text)


def test_fetch_is_read_only_with_timeout():
    src = inspect.getsource(pbf.main)
    assert "SET TRANSACTION READ ONLY" in src and "statement_timeout" in src
    assert "rollback()" in src
    for word in ("INSERT", "UPDATE ", "DELETE", "ALTER"):
        assert word not in pbf._PLANS_SQL + pbf._VERDICTS_SQL + src


def test_main_refuses_wrong_port(monkeypatch):
    monkeypatch.setenv("SUPABASE_PORT", "5432")
    assert pbf.main([]) == 2


def test_close_record_crossing_close_above_then_later_close_below():
    # 11-04 crosses (low 89) but closes 91, above 90; 11-05 closes 87.
    rec = pbf.analyse([_plan()], {"ABC": BARS}, [], {})[0]
    assert rec["cross_session"] == 2
    assert rec["cross_close_pct"] == round((91 - 90) / 90 * 100, 2)
    assert rec["closed_below"] == "yes" and rec["first_close_below"] == 3
    assert rec["sessions_after"] == 1


def test_close_record_crossing_close_below():
    bars = BARS[:2] + [_bar(date(2026, 11, 4), 88, close=89.0), BARS[3]]
    rec = pbf.analyse([_plan()], {"ABC": bars}, [], {})[0]
    assert rec["cross_close_pct"] == round((89 - 90) / 90 * 100, 2) < 0
    assert rec["closed_below"] == "yes" and rec["first_close_below"] == 2
    # Close exactly at the level counts as at/below.
    bars = BARS[:2] + [_bar(date(2026, 11, 4), 88, close=90.0)]
    rec = pbf.analyse([_plan()], {"ABC": bars}, [], {})[0]
    assert rec["cross_close_pct"] == 0.0 and rec["first_close_below"] == 2
    assert rec["sessions_after"] == 0


def test_close_record_never_closed_below_and_unknown():
    bars = BARS[:2] + [_bar(date(2026, 11, 4), 89, close=93.0),
                       _bar(date(2026, 11, 5), 88, close=95.0)]
    rec = pbf.analyse([_plan()], {"ABC": bars}, [], {})[0]
    assert rec["closed_below"] == "no" and rec["first_close_below"] is None
    assert rec["sessions_after"] == 1
    # A close after the plan closed is not in force.
    bars2 = bars[:3] + [_bar(date(2026, 11, 5), 85, close=86.0)]
    closed = _et(date(2026, 11, 4), 15)
    rec = pbf.analyse([_plan(closed=closed)], {"ABC": bars2}, [], {})[0]
    assert rec["closed_below"] == "no" and rec["sessions_after"] == 0
    # A non-finite close with no finite close below: unknown.
    bars3 = bars[:3] + [_bar(date(2026, 11, 5), 88, close=float("nan"))]
    rec = pbf.analyse([_plan()], {"ABC": bars3}, [], {})[0]
    assert rec["closed_below"] == "unknown"
    # Not crossed: fields stay None.
    rec = pbf.analyse([_plan(inv=50.0)], {"ABC": BARS}, [], {})[0]
    assert rec["cross_close_pct"] is None and rec["closed_below"] is None
    assert rec["sessions_after"] is None


def test_level_pct():
    assert pbf.level_pct(91, 90) == round(1 / 90 * 100, 2)
    assert pbf.level_pct(90, 90) == 0.0
    for bad in ((None, 90), (91, None), (91, 0), (float("nan"), 90), (91, float("inf"))):
        assert pbf.level_pct(*bad) is None


def test_verdict_price_vs_breached_level():
    d5 = date(2026, 11, 5)
    vs = [_v(11, _et(d5, 10), relation="FOLLOW", price=88.2),     # below
          _v(12, _et(d5, 11), relation="REVISE", new_plan_id=2, price=92.7),  # above
          _v(13, _et(d5, 12), relation="INVALIDATE", price=None)]  # missing
    rec = pbf.analyse([_plan()], {"ABC": BARS}, vs, {2: _plan(pid=2, inv=80.0, entry=92.7)})[0]
    f1, f2, f3 = rec["followups"]
    assert f1["verdict_pct"] == round((88.2 - 90) / 90 * 100, 2) and f1["below_at_verdict"] == "yes"
    assert f2["verdict_pct"] == 3.0 and f2["below_at_verdict"] == "no"
    assert f3["verdict_pct"] is None and f3["below_at_verdict"] == "unknown"
    # At the level counts as below.
    f = pbf.follow_record(_v(14, _et(d5, 13), price=90.0), pbf.crossing_time(date(2026, 11, 4),
                                                                                "close"),
                          {}, None, 90.0)
    assert f["below_at_verdict"] == "yes" and f["verdict_pct"] == 0.0
    s = pbf.summary([rec])
    assert s["below_at_verdict"] == {"yes": 1, "no": 1, "unknown": 1}
    assert s["below_by_relation"][("FOLLOW", "yes")] == 1
    assert s["below_by_relation"][("REVISE", "no")] == 1
    assert s["below_by_relation"][("INVALIDATE", "unknown")] == 1
    assert s["cross_close_below"] == 0 and s["closed_below"] == {"yes": 1}


def test_render_new_sections_no_prices():
    d5 = date(2026, 11, 5)
    vs = [_v(11, _et(d5, 10), relation="FOLLOW", price=88.37),
          _v(12, _et(d5, 11), relation="NO_PLAN", price=91.13)]
    bars = BARS[:2] + [_bar(date(2026, 11, 4), 88.41, close=89.63), BARS[3]]
    recs = pbf.analyse([_plan(inv=90.17, entry=101.29)], {"ABC": bars}, vs, {})
    text = pbf.render(recs, "live", date(2026, 10, 28), date(2026, 12, 6), "close", "abc1234",
                      datetime(2026, 12, 5, 12, tzinfo=UTC), date(2026, 12, 4))
    assert "### Closes after the breach and price at the next verdicts" in text
    assert "crossing session closed at or below the level: 1 of 1 (insufficient)" in text
    assert "any in-force close at or below the level from the crossing on: 1 of 1" in text
    assert "at or below the breached level at verdict time: 1 of 2 (insufficient)" in text
    assert "| FOLLOW | 1 of 1 (insufficient) | 0 | 0 |" in text
    assert "| NO_PLAN | 0 of 1 (insufficient) | 1 | 0 |" in text
    assert "| INVALIDATE | 0 of 0 (insufficient) | 0 | 0 |" in text
    assert "price % from breached inval | below at verdict |" in text
    for price in ("88.37", "91.13", "88.41", "89.63", "90.17", "101.29", "$"):
        assert price not in text
    assert not re.search(r"\bshares?\b", text)
    # Header and separator column counts match in every new table.
    for line_i, line in enumerate(text.splitlines()):
        if line.startswith("|---"):
            assert line.count("|") == text.splitlines()[line_i - 1].count("|")


# ---- new story since the plan (news_timeline record)

TITLE_A = "Zebracorp CFO resigns amid accounting probe"
TITLE_B = "Zebracorp wins quokka contract"


def _item(d, title, in_prompt=True, tone="neutral", n_copies=1):
    return {"date_et": d.isoformat(), "title": title, "source": "x.com", "screen": "passed",
            "screen_reason": "r", "n_screens": 1, "tone": tone, "in_prompt": in_prompt,
            "after_prompt": False, "is_trigger": False, "n_copies": n_copies}


def _tl(sid, items, read="ok", env="live"):
    return {"shadow_key": f"{env}:{sid}", "signal_id": sid, "env": env, "path": "event",
            "read": read, "items": items}


def _ev(sid, ts, **kw):
    v = _v(sid, ts, **kw)
    v["path"] = "event"
    return v


# Plan created 11-24 14:00 UTC (09:00 ET); 11-26 crosses; follow-ups on 11-27.
D24, D25, D26, D27 = (date(2026, 11, d) for d in (24, 25, 26, 27))
TL_BARS = [_bar(D24, 95), _bar(D25, 92), _bar(D26, 89), _bar(D27, 85)]
TL_PLAN = _plan(created=datetime(2026, 11, 24, 14, 0, tzinfo=UTC))


def test_new_story_after_creation_counts_and_neg_counted():
    ex = _tl(11, [_item(D26, TITLE_A, tone="neg"), _item(D25, TITLE_B, tone="pos", n_copies=3)])
    r = pbf.new_story_record(ex, TL_PLAN["created_at"], _et(D27, 10), "event")
    assert r["timeline"] == "new story" and r["timeline_why"] is None
    assert r["new_stories"] == 2 and r["new_neg"] == 1 and r["new_multi_copy"] == 1
    assert r["same_day"] == 0


def test_story_before_or_on_creation_day_does_not_count():
    ex = _tl(11, [_item(date(2026, 11, 23), TITLE_A, tone="neg"), _item(D24, TITLE_B)])
    r = pbf.new_story_record(ex, TL_PLAN["created_at"], _et(D27, 10), "event")
    assert r["timeline"] == "no new story" and r["new_stories"] == 0 and r["new_neg"] == 0
    assert r["same_day"] == 1        # the creation date is unordered, not new


def test_story_not_in_prompt_does_not_count():
    ex = _tl(11, [_item(D26, TITLE_A, in_prompt=False, tone="neg")])
    r = pbf.new_story_record(ex, TL_PLAN["created_at"], _et(D27, 10), "event")
    assert r["timeline"] == "no new story" and r["new_stories"] == 0 and r["new_neg"] == 0


def test_missing_unreadable_or_predating_row_is_no_record():
    r = pbf.new_story_record(None, TL_PLAN["created_at"], _et(D27, 10), "event")
    assert r["timeline"] == "no timeline record" and r["timeline_why"] == "no row"
    assert r["new_stories"] is None
    r = pbf.new_story_record(_tl(11, None, read="error: Timeout"), TL_PLAN["created_at"],
                             _et(D27, 10), "event")
    assert r["timeline"] == "no timeline record" and r["timeline_why"] == "row unreadable"
    # A scheduled review before the 12-03 load predates its record, row or not.
    r = pbf.new_story_record(_tl(11, [_item(D26, TITLE_A)]), TL_PLAN["created_at"],
                             _et(D27, 10), "scheduled_review")
    assert r["timeline"] == "no timeline record" and r["timeline_why"] == "predates record"
    r = pbf.new_story_record(_tl(11, [_item(D26, TITLE_A)]), TL_PLAN["created_at"],
                             _et(date(2026, 12, 3), 10), "scheduled_review")
    assert r["timeline"] == "new story"


def test_timeline_index_latest_row_per_signal_and_json_text():
    import json
    rows = [(datetime(2026, 11, 27, 15, tzinfo=UTC), _tl(11, [])),
            (datetime(2026, 11, 27, 16, tzinfo=UTC), json.dumps(_tl("11", [_item(D26, TITLE_A)]))),
            (datetime(2026, 11, 27, 17, tzinfo=UTC), "not json"),
            (datetime(2026, 11, 27, 17, tzinfo=UTC), {"signal_id": None})]
    idx = pbf.timeline_index(rows)
    assert list(idx) == [11] and len(idx[11]["items"]) == 1
    sql = pbf._TIMELINE_SQL
    assert "stage = 'news_timeline'" in sql and "extra_json->>'signal_id' = ANY" in sql
    assert "extra_json->>'env'" in sql


def _tl_recs():
    vs = [_ev(10, _et(D24, 8), relation="NEW_PLAN", plan_id=1, action="OPEN", price=100.0),
          _ev(11, _et(D27, 10), relation="REVISE", new_plan_id=2, price=86.0),
          _ev(12, _et(D27, 11), relation="REVISE", new_plan_id=3, price=86.0),
          _ev(13, _et(D27, 12), relation="FOLLOW", price=86.0)]
    timelines = pbf.timeline_index([
        (_et(D27, 10, 1), _tl(11, [_item(D26, TITLE_A, tone="neg")])),
        (_et(D27, 11, 1), _tl(12, [_item(D24, TITLE_B), _item(D26, TITLE_A, in_prompt=False)]))])
    by_id = {1: TL_PLAN, 2: _plan(pid=2, inv=78.0, entry=86.0), 3: _plan(pid=3, inv=77.0,
                                                                          entry=86.0)}
    return pbf.analyse([TL_PLAN], {"ABC": TL_BARS}, vs, by_id, timelines=timelines)


def test_analyse_and_summary_labels_by_relation_and_revise_line():
    recs = _tl_recs()
    f1, f2, f3 = recs[0]["followups"]
    assert (f1["timeline"], f2["timeline"], f3["timeline"]) == (
        "new story", "no new story", "no timeline record")
    s = pbf.summary(recs)
    assert s["timeline_by_relation"] == {("REVISE", "new story"): 1,
                                         ("REVISE", "no new story"): 1,
                                         ("FOLLOW", "no timeline record"): 1}
    assert s["revise_new_plans"] == {"new story": 1, "no new story": 1}
    assert s["new_neg"] == 1 and s["new_stories"] == 1
    assert s["timeline_why"] == {"no row": 1}


def test_render_timeline_counts_and_no_titles():
    recs = _tl_recs()
    text = pbf.render(recs, "live", date(2026, 10, 28), date(2026, 12, 6), "close", "abc1234",
                      datetime(2026, 12, 5, 12, tzinfo=UTC), date(2026, 12, 4))
    assert "### New story in the prompt since the plan (news_timeline)" in text
    assert ("REVISEs that wrote a replacement plan (new plan read): 2; with a new story in the "
            "prompt since the breached plan: 1 of 2 (insufficient)") in text
    assert "| REVISE | 1 of 2 (insufficient) | 1 | 0 |" in text
    assert "| FOLLOW | 0 of 0 (insufficient) | 0 | 1 |" in text
    assert "no timeline record (no row)" in text
    # No title text is rendered, in whole or in part.
    for title in (TITLE_A, TITLE_B):
        for word in title.split():
            if len(word) > 3:
                assert word.lower() not in text.lower(), word
    for line_i, line in enumerate(text.splitlines()):
        if line.startswith("|---"):
            assert line.count("|") == text.splitlines()[line_i - 1].count("|")


def test_judged_against():
    assert pbf.judged_against({"plan_id": None, "relation": "NO_PLAN"}, 7) == "none"
    assert pbf.judged_against({"plan_id": 7, "relation": "FOLLOW"}, 7) == "breached"
    assert pbf.judged_against({"plan_id": 9, "relation": "FOLLOW"}, 7) == "other_plan"
    assert pbf.judged_against({"plan_id": 9, "relation": "SEEDED"}, 7) == "created"
    assert pbf.judged_against({"plan_id": 9, "relation": "NEW_PLAN"}, 7) == "created"
