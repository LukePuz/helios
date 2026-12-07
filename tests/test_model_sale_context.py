"""Record-only model_sale_context row on a routed TRIM/EXIT (limitations
audit 2026-12-06 01:23 #1 and #4)."""
from datetime import date, datetime, timezone
from unittest.mock import patch

from agents import crew

NOW = datetime(2026, 12, 7, 15, 0, tzinfo=timezone.utc)


def _run(result, events=None, events_raise=False, ctx=None):
    kw = {"side_effect": RuntimeError("down")} if events_raise else {"return_value": events or []}
    with patch("catalyst_service.client.upcoming_events", **kw), \
         patch("db.get_position_context", return_value=ctx if ctx is not None else {}), \
         patch("db.log_activity_queued") as act:
        crew._model_sale_context(result, now=NOW)
    return act


def test_a_routed_exit_records_the_nearest_event():
    events = [{"scope": "macro", "event_type": "CPI", "event_date": date(2026, 12, 10)},
              {"scope": "macro", "event_type": "FOMC", "event_date": "2026-12-09"}]
    act = _run({"ticker": "NVDA", "action": "EXIT", "conviction": 6, "pass_to_risk": True},
               events, ctx={"profit_target_taken": False})
    (call,) = act.call_args_list
    assert call.args[0] == "model_sale_context" and call.args[1] == "NVDA"
    extra = call.kwargs["extra"]
    assert extra["event_ahead"] == {"scope": "macro", "event_type": "FOMC",
                                    "event_date": "2026-12-09", "days_ahead": 2}
    assert extra["thesis_may_hold"] is True and extra["mech_target_taken"] is False
    assert extra["calendar_status"] == "ok"


def test_no_event_in_window_and_unknown_target():
    act = _run({"ticker": "NVDA", "action": "TRIM", "conviction": 4, "pass_to_risk": True},
               [{"scope": "macro", "event_type": "CPI", "event_date": "2026-12-20"}])
    extra = act.call_args.kwargs["extra"]
    assert extra["event_ahead"] is None and extra["thesis_may_hold"] is False
    assert extra["mech_target_taken"] is None


def test_calendar_failure_still_records():
    act = _run({"ticker": "NVDA", "action": "EXIT", "conviction": 5, "pass_to_risk": True},
               events_raise=True)
    assert act.call_args.kwargs["extra"]["calendar_status"] == "calendar_error:RuntimeError"


def test_only_routed_sales():
    for r in ({"ticker": "NVDA", "action": "HOLD", "pass_to_risk": True},
              {"ticker": "NVDA", "action": "EXIT", "pass_to_risk": False},
              {"ticker": "NVDA", "action": "OPEN", "pass_to_risk": True}):
        _run(r).assert_not_called()


def test_never_raises_and_runs_before_routing():
    with patch("db.log_activity_queued", side_effect=RuntimeError("x")), \
         patch("catalyst_service.client.upcoming_events", return_value=[]), \
         patch("db.get_position_context", return_value={}):
        crew._model_sale_context({"ticker": "NVDA", "action": "EXIT", "pass_to_risk": True})
    order = []
    with patch.object(crew, "_model_sale_context", lambda r: order.append("ctx")), \
         patch.object(crew, "_route_to_approval", lambda *a: order.append("route")), \
         patch.object(crew, "_verdict_vote_shadow", lambda r: None):
        crew._route_guarded({"ticker": "NVDA", "action": "EXIT"}, {}, None)
    assert order == ["ctx", "route"]


def _row(sig, conv, fpass, sid, model=None, mpass=None, key=None):
    from datetime import datetime, timezone
    return {"signal_id": sid, "timestamp": datetime(2026, 12, 7, 15, tzinfo=timezone.utc),
            "signal": sig, "conviction": conv, "final_pass_to_risk": fpass,
            "model_action": model, "model_pass_to_risk": mpass, "story_key": key}


def test_sell_consensus_counts_the_days_sell_grade_verdicts(monkeypatch):
    import config
    monkeypatch.setattr(config, "SAME_DAY_CONSENSUS_RECORD_ENABLED", True)
    from datetime import datetime, timezone
    rows = [_row("TRIM", 6, True, 1, "TRIM", True, "a"), _row("EXIT", 4, True, 2, key="a"),
            _row("HOLD", 7, False, 3, key="b"), _row("TRIM", 6, True, 99)]   # 99 = current
    result = {"ticker": "NVDA", "action": "TRIM", "provenance": {"signal_id": 99}}
    with patch("db.get_same_day_verdicts", return_value=rows) as get:
        rec = crew._same_day_sell_consensus("NVDA", result,
                                            datetime(2026, 12, 7, 16, tzinfo=timezone.utc))
    assert rec["read"] == "ok" and rec["n_earlier"] == 3 and rec["n_sell_grade"] == 2
    assert rec["sell_grade_share"] == round(2 / 3, 4) and rec["n_sell_grade_c5"] == 1
    assert rec["n_model_sell"] == 1 and rec["median_conviction"] == 6
    assert rec["n_distinct_stories"] == 2
    start = get.call_args.args[1]
    assert start.isoformat().startswith("2026-12-07T00:00:00-05:00")


def test_sell_consensus_off_budget_and_errors(monkeypatch):
    import config
    monkeypatch.setattr(config, "SAME_DAY_CONSENSUS_RECORD_ENABLED", True)
    result = {"ticker": "NVDA", "action": "EXIT"}
    with patch.object(config, "SAME_DAY_CONSENSUS_RECORD_ENABLED", False):
        assert crew._same_day_sell_consensus("NVDA", result) is None
    class QueryCanceled(Exception):
        pass
    with patch("db.get_same_day_verdicts", side_effect=QueryCanceled("x")):
        assert crew._same_day_sell_consensus("NVDA", result)["read"] == "skipped_budget"
    with patch("db.get_same_day_verdicts", side_effect=RuntimeError("db")):
        assert crew._same_day_sell_consensus("NVDA", result)["read"] == "error: RuntimeError"


def test_sale_context_row_carries_the_consensus():
    result = {"ticker": "NVDA", "action": "EXIT", "pass_to_risk": True, "conviction": 6}
    with patch("catalyst_service.client.upcoming_events", return_value=[]), \
         patch("db.get_position_context", return_value={}), \
         patch("agents.crew._same_day_sell_consensus", return_value={"read": "ok"}) as c, \
         patch("db.log_activity_queued") as q:
        crew._model_sale_context(result)
    c.assert_called_once()
    assert q.call_args.kwargs["extra"]["same_day_consensus"] == {"read": "ok"}
