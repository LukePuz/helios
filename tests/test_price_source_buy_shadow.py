"""Price-source buy shadow (roadmap 04ee, audit 2026-11-24-1056 #4): on an
OPEN/ADD at the entry path, a record of whether the brief's price was the
daily-bar fallback or stale during regular hours, the minutes since the
open, and at sizing the gap to the sizing quote. Record only: no read of its
own, routing unchanged. No DB, broker or LLM."""
import copy
import importlib.util
import os
import re
from contextlib import ExitStack
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

import config
from agents import crew

OPEN_0944 = datetime(2026, 11, 24, 14, 44, tzinfo=timezone.utc)     # Tue 09:44 ET
PRE_0800 = datetime(2026, 11, 24, 13, 0, tzinfo=timezone.utc)       # 08:00 ET
THANKSGIVING = datetime(2026, 11, 26, 16, 0, tzinfo=timezone.utc)   # 11:00 ET, closed


def _result(action="OPEN", **trig):
    t = {"path": "event", "source": "news", "title": "t", "new_fact": True}
    t.update(trig)
    return {"ticker": "NVDA", "action": action, "conviction": 7, "thesis_bucket": "Accelerator",
            "reasoning": "r", "pass_to_risk": True,
            "provenance": {"prompt_sha": "abc", "model": "m", "signal_id": 99, "trigger": t}}


FALLBACK = dict(brief_price=165.05, brief_price_source="latest_quote",
                brief_price_quote_source="daily_fallback", brief_price_is_stale=True,
                brief_price_age_s=None)
FRESH = dict(brief_price=157.5, brief_price_source="latest_quote", brief_price_quote_source="1min",
             brief_price_is_stale=False, brief_price_age_s=40.0)
PREMARKET = dict(brief_price=157.9, brief_price_source="session_quote",
                 brief_price_quote_source=None, brief_price_is_stale=None, brief_price_age_s=962.5)


@pytest.mark.switches(PRICE_SOURCE_BUY_SHADOW_ENABLED=True)
class TestRecord:
    def test_the_0944_add_on_the_daily_fallback(self):
        r = crew._price_source_buy_record(_result("ADD", **FALLBACK), now=OPEN_0944)
        assert r["would_block_price_source"] is True
        assert r["reasons"] == ["daily_fallback", "stale_in_rth"]
        assert r["rth"] is True and r["minutes_since_open"] == 14.0
        assert r["brief_price_quote_source"] == "daily_fallback" and r["brief_price_is_stale"] is True
        assert r["brief_vs_fresh_pct"] is None and r["fresh_at"] == "gate: no fresh read"

    def test_a_1min_quote_does_not_block(self):
        r = crew._price_source_buy_record(_result(**FRESH), now=OPEN_0944)
        assert r["would_block_price_source"] is False and r["reasons"] == []

    def test_stale_blocks_only_in_regular_hours(self):
        stale = dict(FRESH, brief_price_is_stale=True)
        assert crew._price_source_buy_record(_result(**stale), now=OPEN_0944)["reasons"] == ["stale_in_rth"]
        pre = crew._price_source_buy_record(_result(**stale), now=PRE_0800)
        assert pre["rth"] is False and pre["minutes_since_open"] is None
        assert pre["would_block_price_source"] is False
        hol = crew._price_source_buy_record(_result(**stale), now=THANKSGIVING)
        assert hol["rth"] is False and hol["would_block_price_source"] is False

    def test_a_premarket_session_quote_does_not_block(self):
        r = crew._price_source_buy_record(_result(**PREMARKET), now=PRE_0800)
        assert r["would_block_price_source"] is False and r["brief_price_source"] == "session_quote"

    def test_no_brief_price_record_is_unknown_not_false(self):
        r = crew._price_source_buy_record(_result(), now=OPEN_0944)          # a scan or review path
        assert r["would_block_price_source"] is None and r["brief_price_source"] is None
        r = crew._price_source_buy_record({"ticker": "NVDA", "provenance": None}, now=OPEN_0944)
        assert r["would_block_price_source"] is None

    def test_it_never_raises(self):
        with patch("market_data.is_market_hours", side_effect=RuntimeError("x")):
            assert crew._price_source_buy_record(_result(**FALLBACK), now=OPEN_0944) == {
                "error": "RuntimeError"}


@pytest.mark.switches(PRICE_SOURCE_BUY_SHADOW_ENABLED=False)
def test_off_there_is_no_record():
    assert crew._price_source_buy_record(_result(**FALLBACK), now=OPEN_0944) is None


@pytest.mark.switches(PRICE_SOURCE_BUY_SHADOW_ENABLED=True)
def test_the_sizing_gap():
    res = _result("ADD", **FALLBACK)
    rec = crew._price_source_buy_record(res, now=OPEN_0944)
    info = {"source": "latest_quote", "quote_price_source": "1min", "is_stale": False}
    out = crew._price_source_buy_fresh(rec, res, 155.0, info)
    assert out["brief_vs_fresh_pct"] == round((155.0 - 165.05) / 165.05 * 100, 3) == -6.089
    assert (out["fresh_at"], out["fresh_source"], out["fresh_quote_source"], out["fresh_is_stale"]) == (
        "sizing", "latest_quote", "1min", False)
    assert rec["brief_vs_fresh_pct"] is None                         # a copy: the gate's record stays
    no_brief = crew._price_source_buy_fresh(rec, _result(), 155.0, info)
    assert no_brief["brief_vs_fresh_pct"] is None and no_brief["fresh_at"] == "sizing"
    assert crew._price_source_buy_fresh(None, res, 1.0, info) is None
    assert crew._price_source_buy_fresh({"error": "X"}, res, 1.0, info) == {"error": "X"}


# ── through the route ───────────────────────────────────────────────────────

def _route(enabled, trig=FALLBACK, action="ADD", entry_gate=False, shares=2, price=155.0,
           swap=False):
    sizing = {"shares_initial": shares, "initial_dollar": shares * price, "position_size_pct": 0.1,
              "order_pct": 0.1, "initial_entry_pct": 0.55, "flags": [] if shares else ["too small"],
              "stop_loss_price": price * 0.9, "atr_stop": 4.0}
    record = crew._price_source_buy_record

    def get_price(ticker, client, info=None):
        if info is not None:
            info.update(source="latest_quote", as_of=None, is_stale=False, as_of_utc=None,
                        quote_price_source="1min")
        return price
    with ExitStack() as st:
        st.enter_context(patch("agents.crew._price_source_buy_record",
                               side_effect=lambda r, now=None: record(r, now=OPEN_0944)))
        st.enter_context(patch("config.PRICE_SOURCE_BUY_SHADOW_ENABLED", enabled))
        st.enter_context(patch("config.MICRO_TIER_NAME_CAP_ENABLED", False))
        st.enter_context(patch("config.ADD_LOSER_GATE_MODE", "off"))
        st.enter_context(patch("db.has_active_approval", return_value=False))
        st.enter_context(patch("db.get_last_executed_approval", return_value=None))
        st.enter_context(patch("db.is_near_earnings", return_value=False))
        st.enter_context(patch("catalyst_service.gates.catalyst_gate_check",
                               return_value={"approved": True}))
        gp = st.enter_context(patch("agents.crew._get_price", side_effect=get_price))
        st.enter_context(patch("agents.crew.new_fact_gate", return_value=None))
        st.enter_context(patch("agents.crew._rule_shadow_average_down"))
        if entry_gate:
            st.enter_context(patch("db.get_last_broker_exit", return_value={
                "exit_at": "x", "hours_since": 30.0, "lots": 1, "lot_outcome_pct": [-20.0],
                "lot_alpha_pct": [-15.0], "lot_convictions": [7], "entries_since_exit": 0}))
            st.enter_context(patch("config.STOPOUT_REENTRY_GATE_DAYS", 10))
            st.enter_context(patch("config.STOPOUT_REENTRY_SHADOW_ENABLED", True))
        rm_cls = st.enter_context(patch("risk_manager.RiskManager"))
        lpa = st.enter_context(patch("db.log_pending_approval", return_value=-1))
        ls = st.enter_context(patch("db.log_signal"))
        ex = st.enter_context(patch("execution.execute_manual"))
        rm = rm_cls.return_value
        rm.size_position.return_value = copy.deepcopy(sizing)
        if swap:          # cash-blocked first, sized after the swap sale (the re-size site)
            blocked = dict(sizing, shares_initial=0, cash_blocked=True, flags=["cash"])
            rm.size_position.side_effect = [copy.deepcopy(blocked), copy.deepcopy(sizing)]
            rm.find_swap_candidate.return_value = {"ticker": "AMD", "conviction": 4, "qty": 1,
                                                   "unrealized_pl": 1.0}
            rm.would_size_after_swap.return_value = 2
            st.enter_context(patch("market_data.is_market_hours", return_value=True))
            st.enter_context(patch("agents.crew._wait_for_swap_cash"))
            st.enter_context(patch("alerts._send"))
            ex.return_value = {"success": True}
        rm.check_concentration.return_value = {"passed": True, "flags": []}
        rm.check_correlation.return_value = {"reduce_by": 0}
        rm.micro_name_cap.return_value = None
        crew._route_to_approval(_result(action, **trig), {"regime": "Neutral"}, rm_cls.return_value)
    return {"approval": lpa.call_args.kwargs if lpa.called else None,
            "signals": [(c.args, c.kwargs) for c in ls.call_args_list],
            "sized": [(c.args, c.kwargs) for c in rm.size_position.call_args_list],
            "executed": [(c.args, c.kwargs) for c in ex.call_args_list],
            "price_reads": gp.call_count}


_WALL_CLOCK = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?\+00:00$")


def _clockless(v):
    if isinstance(v, dict):
        return {k: _clockless(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return type(v)(_clockless(x) for x in v)
    if isinstance(v, str) and _WALL_CLOCK.match(v):
        return "<wall clock>"
    return v


def _without_record(out):
    out = copy.deepcopy(out)
    if out["approval"]:
        out["approval"]["risk_json"].pop("price_source_buy", None)
    for _, kw in out["signals"]:
        if isinstance(kw.get("decision"), dict):
            kw["decision"].pop("price_source_buy", None)
    return _clockless(out)


def _gate_rows(out):
    return [kw for args, kw in out["signals"] if args[1] == "ENTRY_GATE_BLOCKED"]


def test_a_blocked_buy_carries_the_record_on_its_gate_row():
    out = _route(True, entry_gate=True)
    (row,) = _gate_rows(out)
    rec = row["decision"]["price_source_buy"]
    assert rec["would_block_price_source"] is True and rec["minutes_since_open"] == 14.0
    assert rec["brief_vs_fresh_pct"] is None and rec["fresh_at"] == "gate: no fresh read"
    assert out["approval"] is None and out["price_reads"] == 0       # no price read was added


def test_a_sized_buy_carries_the_gap_on_its_approval():
    out = _route(True)
    rec = out["approval"]["risk_json"]["price_source_buy"]
    assert rec["fresh_at"] == "sizing" and rec["brief_vs_fresh_pct"] == -6.089
    assert rec["fresh_quote_source"] == "1min" and rec["would_block_price_source"] is True
    assert out["price_reads"] == 1                                  # the sizing read, as before


def test_the_swap_resize_carries_the_gap_too():
    out = _route(True, swap=True)
    assert len(out["sized"]) == 2                                   # sized, swapped, re-sized
    assert out["executed"][0][0][:2] == ("AMD", "SELL")
    rec = out["approval"]["risk_json"]["price_source_buy"]
    assert rec["fresh_at"] == "sizing" and rec["brief_vs_fresh_pct"] == -6.089
    assert out["price_reads"] == 1


@pytest.mark.parametrize("case", [{}, {"entry_gate": True}, {"shares": 0}, {"action": "OPEN"},
                                  {"trig": FRESH}, {"trig": {}}, {"swap": True}])
def test_routing_is_unchanged_with_the_record(case):
    on, off = _route(True, **case), _route(False, **case)
    assert _without_record(on) == _without_record(off)
    assert on["price_reads"] == off["price_reads"]


def test_a_sell_gets_no_record():
    with patch("agents.crew._price_source_buy_record") as rec, \
         patch("db.has_active_approval", return_value=False), \
         patch("agents.crew._get_positions", return_value=None), \
         patch("db.log_signal"), patch("alerts._send"):
        crew._route_to_approval(_result("EXIT"), {"regime": "Neutral"}, MagicMock())
    rec.assert_not_called()


# ── the readout ──────────────────────────────────────────────────────────────

_P = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                  "scripts", "price_source_buy_readout.py")
_spec = importlib.util.spec_from_file_location("price_source_buy_readout_t", _P)
psr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(psr)


def test_readout_counts_per_day():
    verdicts = [
        # (signal_id, et_date, et_time, ticker, action, trigger)
        (1, "2026-11-24", "09:44", "NVDA", "ADD", FALLBACK),
        (2, "2026-11-24", "09:50", "NVDA", "ADD", dict(FRESH, brief_price_is_stale=True)),
        (3, "2026-11-24", "11:00", "AMD", "OPEN", FRESH),
        (4, "2026-11-24", "07:30", "NVDA", "ADD", PREMARKET),
        (5, "2026-11-24", "12:00", "MU", "OPEN", {}),
        (6, "2026-11-23", "09:41", "NVDA", "ADD", dict(FRESH, brief_price_is_stale=True)),
    ]
    records = {1: {"would_block_price_source": True, "brief_vs_fresh_pct": -6.089,
                   "reasons": ["daily_fallback", "stale_in_rth"], "minutes_since_open": 14.0},
               3: {"would_block_price_source": False, "brief_vs_fresh_pct": 0.5, "reasons": [],
                   "minutes_since_open": 90.0}}
    out = psr.tally(verdicts, records)
    d = out["2026-11-24"]
    assert (d["buys"], d["would_block"], d["daily_fallback"], d["stale_in_rth"], d["unknown"],
            d["recorded"]) == (5, 2, 1, 2, 1, 2)
    assert d["gaps_blocked"] == [-6.089] and d["first30"] == 2
    assert out["2026-11-23"]["would_block"] == 1 and out["2026-11-23"]["derived"] == 1
    text = psr.readout(out)
    assert "| 2026-11-24 | 5 | 2 | 1 | 2 | 1 | 2 | -6.09 | -6.09 |" in text
    assert "buy gate (Luke)" in text and "should" not in text.lower()


def test_readout_takes_reasons_and_minutes_from_the_record():
    """A verdict written at 09:29 that routed at 09:31: the record (route
    time) says stale_in_rth; derived from 09:29 it would be no reason. The
    reason columns follow the record, and so does first 30 min."""
    stale = dict(FRESH, brief_price_is_stale=True)
    v = [(7, "2026-11-24", "09:29", "NVDA", "ADD", stale)]
    rec = {7: {"would_block_price_source": True, "reasons": ["stale_in_rth"],
               "minutes_since_open": 1.0, "brief_vs_fresh_pct": None}}
    d = psr.tally(v, rec)["2026-11-24"]
    assert (d["would_block"], d["stale_in_rth"], d["first30"], d["recorded"]) == (1, 1, 1, 1)
    assert psr.tally(v, {})["2026-11-24"]["would_block"] == 0           # derived from 09:29
    late = {7: dict(rec[7], minutes_since_open=None)}                    # a holiday: no minutes
    assert psr.tally(v, late)["2026-11-24"]["first30"] == 0


def test_readout_first30_needs_a_weekday_when_derived():
    sat = [(8, "2026-11-21", "09:40", "NVDA", "ADD", FALLBACK)]          # a Saturday
    d = psr.tally(sat, {})["2026-11-21"]
    assert d["would_block"] == 1 and d["daily_fallback"] == 1 and d["first30"] == 0


def test_readout_refuses_without_the_transaction_pooler(monkeypatch):
    monkeypatch.setenv("SUPABASE_PORT", "5432")
    with patch.object(psr, "_fetch") as f:
        assert psr.main([]) == 2
    f.assert_not_called()
    src = open(_P).read()
    assert "READ ONLY" in src and "rollback()" in src
    for verb in ("INSERT", "UPDATE ", "DELETE", "set_state", "log_activity"):
        assert verb not in src
