"""agents/adverse_vs_plan.py (audit 2026-11-26 16:53 #1): the held event
verdict record beside the judged plan's primary_risk, the resolution-catalyst
engineering flag, plans.observe's seen["plan"], and the analyst wiring.

The fixture (tests/fixtures/adverse_vs_plan_fixture.json) is 17 live held
event verdicts read from signals and trade_plans (read-only, port 6543): the
7 the audit named (106090, 106091, 105805, 89452, 89660, 94961, 95920) and 10
others, of which 4 more name a resolution-type catalyst (89898, 93910, 95080,
95461) and 6 name another (93898, 98384, 100710, 101542, 105538, 105740).
Its resolution_matches column is RESOLUTION_PATTERNS version 1's output on
each stored catalyst text; no price, level or share count is in it."""
import json
import os
from contextlib import ExitStack
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from agents import adverse_vs_plan as avp
from agents import analyst, plans

_FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures",
                        "adverse_vs_plan_fixture.json")
with open(_FIXTURE) as f:
    ROWS = json.load(f)
BY_ID = {r["signal_id"]: r for r in ROWS}
AUDIT_IDS = {106090, 106091, 105805, 89452, 89660, 94961, 95920}


def _inputs(row):
    """trigger, parsed, plan record and judged plan as analyze has them."""
    trigger = {"path": row["path"], "title_tone": row["title_tone"], "new_fact": row["new_fact"]}
    parsed = {"action": row["action"],
              "catalyst": {"event": row["catalyst_event"], "date": row["catalyst_date"]}}
    plan_rec = {"relation": row["relation"], "plan_says": row["plan_says"],
                "plan_why": row["plan_why"], "plan_id": row["plan_id"], "held": True}
    judged = {"id": row["plan_id"], "primary_risk": row["primary_risk"]}
    return trigger, parsed, plan_rec, judged


# ── the fixture ─────────────────────────────────────────────────────────────

def test_fixture_shape():
    assert len(ROWS) == 17 and len(BY_ID) == 17
    assert {r["signal_id"] for r in ROWS if r["audit_named"]} == AUDIT_IDS
    assert all(r["path"] == "event" for r in ROWS)
    assert not any("$" in json.dumps(r) for r in ROWS)


def test_regex_reproduces_the_frozen_matches_on_every_row():
    for r in ROWS:
        assert avp.resolution_matches(r["catalyst_event"]) == r["resolution_matches"], r["signal_id"]


def test_flag_counts_on_the_fixture():
    flagged = {r["signal_id"] for r in ROWS if r["resolution_matches"]}
    assert flagged == {89452, 89660, 89898, 93910, 94961, 95080, 95461, 95920, 106090, 106091}
    # 6 of the audit's 7: 105805's catalyst is "Potential update on US export
    # regulations ...", which names no end of the item.
    assert AUDIT_IDS - flagged == {105805}
    assert BY_ID[106090]["resolution_matches"] == ["resolution", "resumption"]
    assert BY_ID[93910]["resolution_matches"] == ["conclusion"]
    assert BY_ID[106091]["resolution_matches"] == ["easing"]


def test_record_on_106090_stores_the_raw_fields():
    row = BY_ID[106090]
    rec = avp.adverse_vs_plan_record(*_inputs(row), "ongoing")
    assert rec == {
        "version": 1, "flag_kind": "engineering_flag", "plan_id": 57,
        "relation": "FOLLOW", "plan_says": "hold", "plan_why": "within plan",
        "title_tone": "neg", "new_fact": True,
        "primary_risk": "Regulatory scrutiny in China or a slowdown in hyperscaler capex "
                        "could undermine the thesis.",
        "catalyst_event": "Resolution of regulatory issues and resumption of server "
                          "shipments to affected countries",
        "catalyst_date": "ongoing", "catalyst_kind": "ongoing",
        "catalyst_is_resolution": True, "resolution_matches": ["resolution", "resumption"],
        "resolution_regex_version": 1, "resolution_regex_sha": avp.regex_sha()}


def test_record_on_each_fixture_row():
    for r in ROWS:
        rec = avp.adverse_vs_plan_record(*_inputs(r), r["catalyst_kind"])
        assert rec["catalyst_is_resolution"] is bool(r["resolution_matches"]), r["signal_id"]
        assert rec["relation"] == r["relation"] and rec["plan_id"] == r["plan_id"]
        assert rec["primary_risk"] == r["primary_risk"] and rec["catalyst_kind"] == r["catalyst_kind"]
        assert rec["title_tone"] == r["title_tone"] and rec["new_fact"] is r["new_fact"]


def test_revise_add_row_keeps_its_relation():
    rec = avp.adverse_vs_plan_record(*_inputs(BY_ID[93898]), None)
    assert rec["relation"] == "REVISE" and rec["catalyst_is_resolution"] is False
    assert rec["resolution_matches"] == [] and rec["catalyst_kind"] is None


# ── the regex ───────────────────────────────────────────────────────────────

def test_regex_sha_is_stable_and_follows_the_patterns():
    base = avp.regex_sha()
    assert len(base) == 12 and avp.regex_sha() == base
    with patch.object(avp, "RESOLUTION_PATTERNS", avp.RESOLUTION_PATTERNS[:-1]):
        assert avp.regex_sha() != base
    names = [n for n, _ in avp.RESOLUTION_PATTERNS]
    assert len(names) == len(set(names)) == 9


@pytest.mark.parametrize("text, names", [
    ("Export restrictions lifted", ["lifting"]),
    ("Lifting of the export ban", ["lifting"]),
    ("Regulatory clearance of the deal", ["clearance"]),
    ("Settlement with the DOJ", ["settlement"]),
    ("Service restoration after the outage", ["restoration"]),
    ("Class action dismissed", ["dismissal"]),
    ("Eased curbs on chip exports", ["easing"]),
    ("Shipments resume to the region", ["resumption"]),
    ("Q4 earnings report", []),
    ("Potential update on export rules", []),
    ("Margin lift from the new product", []),
    ("Ease of use drives adoption", []),
    ("Higher resolution displays launch", ["resolution"]),   # a known loose match
])
def test_regex_wording(text, names):
    assert avp.resolution_matches(text) == names


def test_no_event_text_is_none_not_false():
    for v in (None, "", "   ", 7, {"x": 1}):
        assert avp.resolution_matches(v) is None
    rec = avp.adverse_vs_plan_record({"path": "event"}, {"catalyst": {"date": "ongoing"}},
                                     {"held": True}, None, None)
    assert rec["catalyst_is_resolution"] is None and rec["resolution_matches"] is None


# ── which verdicts get it ───────────────────────────────────────────────────

def test_only_held_event_verdicts():
    t, p, rec, j = _inputs(BY_ID[106090])
    assert avp.adverse_vs_plan_record({**t, "path": "scheduled_review"}, p, rec, j, None) is None
    assert avp.adverse_vs_plan_record({**t, "path": "daily_scan"}, p, rec, j, None) is None
    assert avp.adverse_vs_plan_record(t, p, {**rec, "held": False}, j, None) is None
    assert avp.adverse_vs_plan_record(t, p, {"relation": "ERROR", "error": "x"}, j, None) is None
    assert avp.adverse_vs_plan_record(None, p, rec, j, None) is None
    assert avp.adverse_vs_plan_record(t, p, None, j, None) is None


def test_no_judged_plan_leaves_the_plan_fields_empty():
    t, p, _, _ = _inputs(BY_ID[106090])
    rec = avp.adverse_vs_plan_record(t, p, {"relation": "SEEDED", "held": True}, None, "ongoing")
    assert rec["relation"] == "SEEDED" and rec["plan_id"] is None and rec["primary_risk"] is None
    assert rec["plan_says"] is None and rec["catalyst_is_resolution"] is True


def test_malformed_fields():
    rec = avp.adverse_vs_plan_record({"path": "event", "new_fact": "true", "title_tone": None},
                                     "not a dict", {"held": True}, "nor this", 5)
    assert rec["new_fact"] is None and rec["catalyst_event"] is None
    assert rec["catalyst_kind"] is None and rec["plan_id"] is None
    rec = avp.adverse_vs_plan_record({"path": "event"}, {"catalyst": "Resolution of x"},
                                     {"held": True}, {"id": 1, "primary_risk": 3}, None)
    assert rec["catalyst_event"] is None and rec["primary_risk"] is None
    long = "Resolution " + "x" * 400
    rec = avp.adverse_vs_plan_record({"path": "event"},
                                     {"catalyst": {"event": long, "date": date(2026, 12, 1)}},
                                     {"held": True}, {"id": 1, "primary_risk": long}, None)
    assert len(rec["catalyst_event"]) == 300 and len(rec["primary_risk"]) == 300
    assert rec["catalyst_date"] == "2026-12-01" and rec["catalyst_is_resolution"] is True


# ── plans.observe's seen["plan"] ────────────────────────────────────────────

TODAY = date(2026, 10, 29)
NOW = datetime(2026, 10, 29, 15, 0, tzinfo=timezone.utc)
PARSED = {"action": "HOLD", "thesis_bucket": "Compounder",
          "valuation": {"bull_case_target": "$650", "downside_scenario": "$480"},
          "catalyst": {"event": "Resolution of the probe", "date": "ongoing"},
          "expectation_gap": {"primary_risk": "Regulatory scrutiny"}}


def _plan(**kw):
    p = plans.plan_from_verdict("NVDA", PARSED, 7, 540.0, TODAY)
    p.update(id=11, created_at=NOW - timedelta(days=2), last_seen_at=None, revision=0)
    p.update(kw)
    return p


def test_observe_puts_the_judged_plan_in_seen():
    plan = _plan()
    seen: dict = {}
    with patch("db.get_position_stop", return_value={"entry_price": 500.0, "stop_price": 470.0}), \
         patch("db.get_active_plan", return_value=plan), patch("db.touch_plan"):
        out = plans.observe("NVDA", PARSED, "HOLD", 7, "Current Price: $545.00", now=NOW, seen=seen)
    assert out["relation"] == "FOLLOW" and out["held"] is True
    assert seen["plan"] is plan and seen["plan"]["primary_risk"] == "Regulatory scrutiny"
    assert "adverse_vs_plan" not in out   # the analyst adds it, after catalyst_kind


def test_observe_seeded_leaves_seen_empty_and_seen_is_optional():
    stop = {"entry_price": 500.0, "stop_price": 450.0, "thesis_bucket": "Compounder"}
    seen: dict = {}
    with patch("db.get_position_stop", return_value=stop), \
         patch("db.get_active_plan", return_value=None), patch("db.insert_plan", return_value=3):
        out = plans.observe("NVDA", PARSED, "HOLD", 6, "Current Price: $540.00", now=NOW, seen=seen)
        assert plans.observe("NVDA", PARSED, "HOLD", 6, "Current Price: $540.00",
                             now=NOW)["relation"] == "SEEDED"
    assert out["relation"] == "SEEDED" and seen == {}


# ── analyst wiring ──────────────────────────────────────────────────────────

def _provenance(plan_out, judged, trigger, kind="ongoing", avp_exc=None):
    body = json.dumps({"action": "HOLD", "conviction": 7, "reasoning": "r", "sources": [],
                       "thesis_bucket": "Compounder",
                       "catalyst": {"event": "Resolution of regulatory issues", "date": "ongoing"}})
    log_signal = MagicMock()

    def _observe(ticker, parsed, action, conviction, brief, now=None, seen=None):
        if seen is not None and judged is not None:
            seen["plan"] = judged
        return dict(plan_out) if plan_out is not None else None

    with ExitStack() as stack:
        for p in (patch("agents.analyst._call_ollama", return_value=body),
                  patch("knowledge_loader.load_thesis", return_value=""),
                  patch("knowledge_loader.load_philosophy", return_value=""),
                  patch("agents.chase_risk.compute_chase_risk", return_value=None),
                  patch("agents.price_action.compute_price_action", return_value=None),
                  patch("db.get_fundamentals", return_value={"market_cap": 1}),
                  patch("db.get_conviction_calibration", return_value=[]),
                  patch("db.log_signal", log_signal), patch("feed.emit"),
                  patch("earnings_claim.earnings_claim_check",
                        return_value={"catalyst_kind": kind}),
                  patch("agents.plans.observe", side_effect=_observe)):
            stack.enter_context(p)
        if avp_exc is not None:
            stack.enter_context(patch("agents.adverse_vs_plan.adverse_vs_plan_record",
                                      side_effect=avp_exc))
        analyst.analyze({"ticker": "NVDA", "role": "Compounder"}, situation_brief="b",
                        regime_packet={"regime": "Neutral", "score": 50, "reasoning": ""},
                        trigger=trigger)
    return log_signal.call_args.kwargs["provenance"]


_HELD_FOLLOW = {"relation": "FOLLOW", "plan_says": "hold", "plan_why": "within plan",
                "plan_id": 57, "held": True}
_JUDGED = {"id": 57, "primary_risk": "Regulatory scrutiny in China"}
_EVENT = {"path": "event", "title_tone": "neg", "new_fact": True}


def test_analyst_writes_it_on_a_held_event_verdict():
    rec = _provenance(_HELD_FOLLOW, _JUDGED, _EVENT)["plan"]["adverse_vs_plan"]
    assert rec["plan_id"] == 57 and rec["primary_risk"] == "Regulatory scrutiny in China"
    assert rec["catalyst_event"] == "Resolution of regulatory issues"
    assert rec["catalyst_kind"] == "ongoing" and rec["catalyst_is_resolution"] is True
    assert rec["title_tone"] == "neg" and rec["new_fact"] is True and rec["relation"] == "FOLLOW"


def test_analyst_leaves_other_verdicts_alone():
    prov = _provenance({**_HELD_FOLLOW, "held": False}, _JUDGED, _EVENT)
    assert "adverse_vs_plan" not in prov["plan"]
    prov = _provenance(_HELD_FOLLOW, _JUDGED, {**_EVENT, "path": "scheduled_review"})
    assert "adverse_vs_plan" not in prov["plan"]
    assert _provenance(None, None, _EVENT)["plan"] is None


def test_analyst_records_an_error_and_keeps_the_verdict():
    prov = _provenance(_HELD_FOLLOW, _JUDGED, _EVENT, avp_exc=RuntimeError("x"))
    assert prov["plan"]["adverse_vs_plan"] == {"error": "RuntimeError"}
    assert prov["plan"]["relation"] == "FOLLOW"
