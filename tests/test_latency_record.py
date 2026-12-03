"""Latency ledger (record only, config LATENCY_RECORD_ENABLED): verdict rows'
provenance.llm_call carries analyze_started_at, pre_call_ms, call_ms and
post_reply_ms; the entry_ref_age row of an OPEN/ADD market BUY carries
fill_to_stop_ms, stop_place_outcome and stop_place_attempts. Clock reads only:
the order, the prompt and the template shas are unchanged."""
import inspect
import time
import types
from unittest.mock import MagicMock, patch

import pytest
import requests

import config
import execution
from agents import analyst
import test_entry_ref_age as _er     # its execute_approved harness (a module import: no re-collection)
import test_ollama_ps_record as _ps  # its analyze harness

pytestmark = pytest.mark.switches(LATENCY_RECORD_ENABLED=True)


# ── verdict path ─────────────────────────────────────────────────────────────

class _Clock:
    """A fake for analyst._time: monotonic() is a counter the test advances."""
    def __init__(self):
        self.t = 1000.0

    def monotonic(self):
        return self.t

    def advance(self, s):
        self.t += s


def _fake_time(clock):
    return types.SimpleNamespace(monotonic=clock.monotonic, time=time.time, sleep=time.sleep)


def _analyze_clocked(post=None, post_effect=None):
    """analyze with a fake clock: the knowledge load takes 2 s, the model
    request 100 s and the rule-shadow read (in the decision dict) 5 s."""
    clock = _Clock()

    def _post(*a, **k):
        clock.advance(100.0)
        if post_effect is not None:
            raise post_effect
        return post

    def _thesis(*a, **k):
        clock.advance(2.0)
        return ""

    def _shadows(*a, **k):
        clock.advance(5.0)
        return None

    with patch.object(analyst, "_time", _fake_time(clock)), \
         patch("knowledge_loader.load_thesis", side_effect=_thesis), \
         patch("agents.analyst._rule_shadows", side_effect=_shadows):
        log_signal = MagicMock()
        with patch("agents.analyst.requests.post", side_effect=_post), \
             patch("agents.analyst.requests.get", side_effect=RuntimeError("no ps")), \
             patch("agents.analyst._ollama_identity", return_value={}), \
             patch("knowledge_loader.load_philosophy", return_value=""), \
             patch("agents.chase_risk.compute_chase_risk", return_value=None), \
             patch("agents.price_action.compute_price_action", return_value=None), \
             patch("db.get_fundamentals", return_value={"market_cap": 1}), \
             patch("db.get_conviction_calibration", return_value=[]), \
             patch("db.log_signal", log_signal), patch("feed.emit"):
            analyst.analyze({"ticker": "MSFT", "role": "Compounder"}, situation_brief="b",
                            regime_packet={"regime": "Neutral", "score": 50, "reasoning": ""})
    return log_signal.call_args


def test_verdict_llm_call_carries_the_ledger():
    call = _analyze_clocked(post=_ps._resp(_ps._BODY))
    llm = call.kwargs["provenance"]["llm_call"]
    assert llm["pre_call_ms"] == 2000.0
    assert llm["call_ms"] == 100000.0
    assert llm["post_reply_ms"] == 5000.0      # counts the decision dict's reads
    assert llm["analyze_started_at"].endswith("+00:00")
    assert llm["eval_count"] == 5               # the call's own stats are kept


def test_post_reply_is_stamped_after_the_decision_dict():
    src = inspect.getsource(analyst._analyze_inner)
    call = src[src.index("signal_id = db.log_signal("):]
    call = call[:call.index("ctx[\"verdict_logged\"] = True")]
    assert "provenance=_with_post_reply_ms(provenance, lat_reply)" in call
    assert call.index("provenance=_with_post_reply_ms") > call.index("decision={")
    assert "provenance=provenance" not in call


def test_failed_call_row_carries_pre_call_and_call_ms_only():
    call = _analyze_clocked(post_effect=requests.exceptions.Timeout())
    assert call.args[1] == "ANALYST_FAILED"
    llm = call.kwargs["provenance"]["llm_call"]
    assert llm["pre_call_ms"] == 2000.0
    assert llm["call_ms"] == 100000.0
    assert "post_reply_ms" not in llm


@pytest.mark.switches(LATENCY_RECORD_ENABLED=False)
def test_off_adds_no_llm_call_key():
    llm = _analyze_clocked(post=_ps._resp(_ps._BODY)).kwargs["provenance"]["llm_call"]
    for k in ("analyze_started_at", "pre_call_ms", "call_ms", "post_reply_ms", "latency_error"):
        assert k not in llm


def test_the_prompt_sent_is_the_same_on_and_off(monkeypatch):
    sent = []
    for flag in (True, False):
        monkeypatch.setattr(config, "LATENCY_RECORD_ENABLED", flag)
        post = MagicMock(return_value=_ps._resp(_ps._BODY))
        with patch("agents.analyst.requests.post", post):
            with patch("agents.analyst.requests.get", side_effect=RuntimeError("x")), \
                 patch("agents.analyst._ollama_identity", return_value={}), \
                 patch("knowledge_loader.load_thesis", return_value=""), \
                 patch("knowledge_loader.load_philosophy", return_value=""), \
                 patch("agents.chase_risk.compute_chase_risk", return_value=None), \
                 patch("agents.price_action.compute_price_action", return_value=None), \
                 patch("db.get_fundamentals", return_value={"market_cap": 1}), \
                 patch("db.get_conviction_calibration", return_value=[]), \
                 patch("db.log_signal"), patch("feed.emit"):
                analyst.analyze({"ticker": "MSFT", "role": "Compounder"}, situation_brief="b",
                                regime_packet={"regime": "Neutral", "score": 50, "reasoning": ""})
        sent.append(post.call_args.kwargs["json"])
    assert sent[0] == sent[1]


def test_call_latency_record_helpers():
    start = analyst.datetime(2026, 11, 26, 14, 0, tzinfo=analyst.timezone.utc)
    assert analyst._call_latency_record(start, 10.0, 10.25, 12.0) == {
        "analyze_started_at": "2026-11-26T14:00:00+00:00", "pre_call_ms": 250.0, "call_ms": 1750.0}
    assert analyst._call_latency_record(start, None, 1.0, 2.0) == {"latency_error": "TypeError"}


@pytest.mark.switches(LATENCY_RECORD_ENABLED=False)
def test_call_latency_record_off_is_empty():
    assert analyst._call_latency_record(None, 1.0, 2.0, 3.0) == {}


def test_with_post_reply_ms_never_raises():
    assert analyst._with_post_reply_ms(None, 1.0) is None
    prov = {"llm_call": None}
    assert analyst._with_post_reply_ms(prov, 1.0) is prov and prov == {"llm_call": None}
    prov = {"llm_call": {}}
    assert analyst._with_post_reply_ms(prov, None) is prov and prov == {"llm_call": {}}
    prov = {"llm_call": {}}
    analyst._with_post_reply_ms(prov, time.monotonic() - 1.0)
    assert prov["llm_call"]["post_reply_ms"] >= 1000.0


def test_call_ollama_is_untouched_and_shas_unchanged():
    src = inspect.getsource(analyst._call_ollama)
    for name in ("lat_", "_call_latency_record", "pre_call_ms", "call_ms"):
        assert name not in src
    assert analyst._template_shas() == {
        "prompt_template_sha": "6b93fe2037b7", "brief_template_sha": "2d7efec589d0",
        "prompt_template_full_sha": "c553694b23b4", "brief_template_full_sha": "a994de527dcd",
        "prompt_db_queries_sha": "1ce9c6ccff32", "addon_template_sha": "ea7b89255103"}


# ── order path ───────────────────────────────────────────────────────────────

def test_filled_open_row_carries_fill_to_stop():
    ok, rows, order, _ = _er._execute()
    assert ok is True and len(rows) == 1
    x = rows[0][4]
    assert isinstance(x["fill_to_stop_ms"], float)
    assert 0.0 <= x["fill_to_stop_ms"] < 60000.0
    assert x["stop_place_outcome"] == "placed"
    assert x["stop_place_attempts"] == 1
    assert "_fill_seen_mono" not in x


def test_failed_stop_places_record_failed_and_three_attempts():
    def _refuse(*a, **k):
        raise RuntimeError("refused")

    extra = (patch("tasks.manage_stop_place", side_effect=_refuse), patch("time.sleep"),
             patch("tasks._queue_reprotect"), patch("tasks.open_manual_action"))
    _, rows, _, _ = _er._execute(extra_patches=extra)
    x = rows[0][4]
    assert x["stop_place_outcome"] == "failed"
    assert x["stop_place_attempts"] == 3
    assert isinstance(x["fill_to_stop_ms"], float)


@pytest.mark.switches(LATENCY_RECORD_ENABLED=False)
def test_off_keys_are_none():
    _, rows, _, _ = _er._execute()
    x = rows[0][4]
    assert (x["fill_to_stop_ms"], x["stop_place_outcome"], x["stop_place_attempts"]) == (None, None, None)


_LEDGER_ROW_KEYS = ("fill_to_stop_ms", "stop_place_outcome", "stop_place_attempts")


def _norm(v):
    """Comparable form of a recorded call argument: datetimes and ISO times
    become placeholders, mocks a marker, functions their qualified name; the entry_ref_age row's own ledger
    keys are left out (they are the record under test)."""
    import re
    from datetime import date, datetime
    from unittest.mock import NonCallableMock
    if isinstance(v, NonCallableMock):
        return "<mock>"
    if callable(v) and not isinstance(v, type):
        return f"<fn {getattr(v, '__qualname__', type(v).__name__)}>"   # closures: by name, not address
    if isinstance(v, (datetime, date)):
        return "<time>"
    if isinstance(v, str):   # ISO times anywhere in the text (JSON state blobs too)
        return re.sub(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?([+-]\d{2}:\d{2}|Z)?",
                      "<time>", v)
    if isinstance(v, dict):
        return {k: _norm(x) for k, x in v.items() if k not in _LEDGER_ROW_KEYS}
    if isinstance(v, (list, tuple)):
        return type(v)(_norm(x) for x in v)
    return v


def _execute_recorded(action, refuse):
    """test_entry_ref_age's execute_approved harness with every side effect
    recorded in order: each db.* call, place_market_order, manage_stop_place,
    time.sleep, alerts._send, send_trade_alert, tasks._queue_reprotect and
    tasks.open_manual_action. Returns (return value, normalised calls)."""
    import db
    from contextlib import ExitStack
    calls = []

    def rec(name, ret=None, effect=None):
        def f(*a, **k):
            calls.append((name, _norm(a), _norm(k)))
            if effect is not None:
                return effect(*a, **k)
            return ret
        return MagicMock(side_effect=f)

    def _refused(*a, **k):
        raise RuntimeError("refused")

    approval = {"id": 171, "ticker": "NVDA", "action": action, "conviction": 7,
                "thesis_bucket": "Accelerator", "stop_loss_price": 90.0,
                "risk_json": {"shares_initial": 1, "price_at_sizing": 100.0,
                              "stop_loss_price": 90.0, "arrival": _er._arrival()}}
    db_fns = {n: rec(f"db.{n}") for n, f in vars(db).items()
              if inspect.isfunction(f) and not n.startswith("_") and f.__module__ == "db"}
    place = {"filled_qty": 1, "fill_price": 100.0, "order_id": 1, "perm_id": 77,
             "status": "Filled", "quote": dict(_er.QUOTE)}
    with ExitStack() as st:
        for p in (patch.multiple("db", **db_fns), patch("ibkr.get_ib"),
                  patch("ibkr.place_market_order", rec("place_market_order", ret=place)),
                  patch("ibkr.get_latest_price", return_value=100.0),
                  patch("market_data.get_priced_quote", return_value=_er._pq()),
                  patch("market_data.check_gap_confirmation", return_value={"status": "no_gap"}),
                  patch("market_data.is_market_hours", return_value=True),
                  patch("execution._whole_position_stop", return_value=(95.0, None)),
                  patch("execution._now_utc", return_value=_er.SUB),
                  patch("tasks.manage_stop_place",
                        rec("manage_stop_place", effect=_refused if refuse else
                            (lambda *a, **k: {"order_id": 9}))),
                  patch("time.sleep", rec("time.sleep")),
                  patch("alerts._send", rec("alerts._send")),
                  patch("alerts.send_trade_alert", rec("send_trade_alert")),
                  patch("tasks._queue_reprotect", rec("tasks._queue_reprotect")),
                  patch("tasks.open_manual_action", rec("tasks.open_manual_action"))):
            st.enter_context(p)
        client = st.enter_context(patch("ibkr.get_client"))
        client.return_value.get_open_position.side_effect = Exception("No open position")
        client.return_value.get_all_positions.return_value = []
        ok = execution.execute_approved(approval)
    return ok, calls


@pytest.mark.parametrize("action", ["OPEN", "ADD"])
@pytest.mark.parametrize("refuse", [False, True], ids=["stop_placed", "stop_refused_3x"])
def test_every_side_effect_is_the_same_on_and_off(monkeypatch, action, refuse):
    runs = []
    for flag in (True, False):
        monkeypatch.setattr(config, "LATENCY_RECORD_ENABLED", flag)
        runs.append(_execute_recorded(action, refuse))
    (ok_on, on), (ok_off, off) = runs
    assert ok_on == ok_off
    assert on == off
    names = [c[0] for c in on]
    assert names.count("place_market_order") == 1
    assert names.count("manage_stop_place") == (3 if refuse else 1)
    if refuse:
        assert "tasks._queue_reprotect" in names and "alerts._send" in names
    row = [c for c in on if c[0] == "db.log_activity_queued" and c[1][0] == "entry_ref_age"]
    assert len(row) == 1


def test_bracket_and_old_refs_record_none():
    ref = {"order_type": "BRACKET", "order_result": {"order_id": 5, "filled_qty": None}}
    with patch("db.log_activity_queued") as act:
        assert execution._record_entry_ref_age("NVDA", {"id": 1}, "OPEN", ref)
    x = act.call_args.args[4]
    assert (x["fill_to_stop_ms"], x["stop_place_outcome"], x["stop_place_attempts"]) == (None, None, None)


def test_note_helpers():
    ref = {}
    execution._note_fill_seen(ref)
    assert isinstance(ref["_fill_seen_mono"], float)
    ref["_fill_seen_mono"] -= 1.5
    execution._note_stop_done(ref, "queued", 2)
    assert ref["fill_to_stop_ms"] >= 1500.0
    assert (ref["stop_place_outcome"], ref["stop_place_attempts"]) == ("queued", 2)
    ref = {}
    execution._note_stop_done(ref, "placed", 1)      # no fill stamp: unknown, not 0
    assert ref["fill_to_stop_ms"] is None
    execution._note_fill_seen(None)                   # never raises
    execution._note_stop_done(None, "placed", 1)


@pytest.mark.switches(LATENCY_RECORD_ENABLED=False)
def test_note_helpers_off_do_nothing():
    ref = {}
    execution._note_fill_seen(ref)
    execution._note_stop_done(ref, "placed", 1)
    assert ref == {}


def test_note_helpers_do_no_io():
    for fn in (execution._note_fill_seen, execution._note_stop_done):
        src = inspect.getsource(fn)
        for io in ("db.", "ibkr", "requests", "redis", "tasks.", "log."):
            assert io not in src


def test_switch_ships_on():
    import importlib.util
    spec = importlib.util.find_spec("config")
    with open(spec.origin, encoding="utf-8") as f:
        assert "\nLATENCY_RECORD_ENABLED = True\n" in f.read()
