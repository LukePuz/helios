"""Gate-aware routing shadow (crew._gate_route_record, record only; roadmap
04ee): after each 72B verdict, would the live buy-side gates block an
OPEN/ADD of the name now? Judged by the live gate's own rule functions on
the same reads, with no writes."""
import itertools
import json
from contextlib import ExitStack
from unittest.mock import patch

import pytest

from agents import crew

_REAL = crew._gate_route_record      # conftest stubs it per test; this is the real one

_STOCK_DOWN = {"read": "ok", "bar_age_days": 1, "below_sma50": True, "below_sma200": True,
               "pct_vs_sma50": -19.91, "pct_vs_sma200": -6.4, "split_suspect": False}
_STOCK_UP = {"read": "ok", "bar_age_days": 1, "below_sma50": False, "below_sma200": False,
             "pct_vs_sma50": 3.0, "pct_vs_sma200": 9.0, "split_suspect": False}
_MKT_DOWN = {"read": "ok", "bar_age_days": 1, "below_sma200": True, "pct_vs_sma200": -1.12,
             "split_suspect": False}
_MKT_UP = {"read": "ok", "bar_age_days": 1, "below_sma200": False, "pct_vs_sma200": 4.0,
           "split_suspect": False}


def _exit(hours):
    return None if hours is None else {"exit_at": "2026-11-19T15:00:00+00:00",
                                       "hours_since": hours, "lot_outcome_pct": [-8.0]}


@pytest.fixture
def reads(monkeypatch):
    """The three reads, set per test: pending approval, last broker exit,
    and the cached-bar trend check per ticker (the stock and the market)."""
    import config
    import db
    st = {"pending": False, "exit": None, "stock": _STOCK_UP, "market": _MKT_UP}
    monkeypatch.setattr(config, "GATE_ROUTE_SHADOW_ENABLED", True)
    monkeypatch.setattr(config, "STOPOUT_REENTRY_SHADOW_ENABLED", True)
    monkeypatch.setattr(config, "ENTRY_QUALITY_SHADOW_ENABLED", True)
    monkeypatch.setattr(config, "STOPOUT_REENTRY_GATE_DAYS", 10)
    monkeypatch.setattr(config, "ENTRY_TREND_GATE_ENABLED", True)
    monkeypatch.setattr(config, "ENTRY_TREND_GATE_MARKET_TICKER", "SPY")
    monkeypatch.setattr(config, "ADD_LOSER_GATE_MODE", "shadow")

    st["bounds"] = []

    def _pending(t, strict=False):
        st["bounds"].append(("pending", db._STATEMENT_BOUND.get()))
        if isinstance(st["pending"], Exception):
            raise st["pending"]
        return st["pending"]

    def _last_exit(t, days, strict=False):
        st["bounds"].append(("exit", db._STATEMENT_BOUND.get()))
        if isinstance(st["exit"], Exception):
            raise st["exit"]
        return st["exit"]
    monkeypatch.setattr(db, "has_active_approval", _pending)
    monkeypatch.setattr(db, "get_last_broker_exit", _last_exit)
    def _trend(t, now=None):
        b = db._PRICE_HISTORY_BOUND.get()
        st["bounds"].append((t, b["timeout_ms"] if b else None))
        return dict(st["market"] if t == "SPY" else st["stock"])
    monkeypatch.setattr(crew, "_entry_trend_check", _trend)
    return st


def test_off_returns_none(reads, monkeypatch):
    import config
    monkeypatch.setattr(config, "GATE_ROUTE_SHADOW_ENABLED", False)
    assert _REAL("NVDA", "HOLD", True) is None


@pytest.mark.parametrize("action", ["OPEN", "ADD"])
def test_a_buy_verdict_is_left_to_the_route_with_no_read(reads, action):
    reads["pending"] = reads["exit"] = AssertionError("read on a buy verdict")
    rec = _REAL("NVDA", action, True, ["held"])
    assert rec == {"version": crew.GATE_ROUTE_VERSION, "verdict_action": action, "held": True,
                   "held_basis": ["held"], "evaluated": False, "basis": "route"}
    assert reads["bounds"] == []


@pytest.mark.parametrize("action", ["TRIM", "EXIT", "SELL"])
def test_a_sell_verdict_is_not_evaluated_and_reads_nothing(reads, action):
    reads["pending"] = reads["exit"] = AssertionError("read on a sell verdict")
    rec = _REAL("NVDA", action, True, ["held"])
    assert rec == {"version": crew.GATE_ROUTE_VERSION, "verdict_action": action, "held": True,
                   "held_basis": ["held"], "evaluated": False, "basis": "sell"}
    assert reads["bounds"] == []


@pytest.mark.parametrize("action", ["HOLD", "WATCH", "PASS"])
def test_the_verdicts_that_do_not_route_are_evaluated(reads, action):
    rec = _REAL("NVDA", action, True)
    assert rec["evaluated"] is True
    assert [b[0] for b in reads["bounds"]] == ["pending", "exit", "NVDA"]


def test_every_read_runs_under_the_timeout(reads, monkeypatch):
    import config
    monkeypatch.setattr(config, "GATE_ROUTE_READ_TIMEOUT_MS", 750)
    reads["stock"], reads["market"] = _STOCK_DOWN, _MKT_DOWN
    rec = _REAL("NVDA", "HOLD", True)
    assert rec["read_timeout_ms"] == 750
    assert rec["evaluated"] is True
    assert reads["bounds"] == [("pending", 750), ("exit", 750), ("NVDA", 750), ("SPY", 750)]


def test_nothing_blocks(reads):
    rec = _REAL("NVDA", "HOLD", True, ["held"])
    assert rec["gate_would_block"] is False
    assert rec["gates"] == []
    assert rec["gate"] is None
    assert rec["reason"] is None
    assert rec["would_skip"] is False
    assert rec["would_reroute"] is False
    assert rec["approval_pending"] == {"read": "ok", "blocked": False}
    assert rec["stopout"]["read"] == "ok"
    assert rec["stopout"]["blocked"] is False
    assert rec["trend"]["blocked"] is False
    assert rec["verdict_action"] == "HOLD"
    assert rec["held_basis"] == ["held"]
    assert rec["not_evaluated"] == ["rebuy_cooldown"]
    assert isinstance(rec["elapsed_ms"], int)


def test_stopout_blocks_held_name_would_reroute(reads):
    reads["exit"] = _exit(114.0)
    rec = _REAL("NVDA", "HOLD", True, ["held", "stop_row"])
    assert rec["gate_would_block"] is True
    assert rec["gates"] == ["stopout"]
    assert rec["gate"] == "stopout"
    assert rec["reason"] == "114.0 h after an exit the bot did not place (gate 10 d)"
    assert rec["would_reroute"] is True
    assert rec["would_skip"] is False
    assert rec["stopout"]["hours_since"] == 114.0


def test_trend_blocks_unheld_name_would_skip(reads):
    reads["stock"], reads["market"] = _STOCK_DOWN, _MKT_DOWN
    rec = _REAL("AVGO", "WATCH", False)
    assert rec["gates"] == ["trend"]
    assert rec["reason"] == ("close -19.91% vs the 50-day and -6.4% vs the 200-day average, "
                             "with SPY -1.12% vs its 200-day")
    assert rec["would_skip"] is True
    assert rec["would_reroute"] is False
    assert rec["trend"]["market"]["ticker"] == "SPY"


def test_all_three_in_the_route_order(reads):
    reads["pending"], reads["exit"] = True, _exit(20.0)
    reads["stock"], reads["market"] = _STOCK_DOWN, _MKT_DOWN
    rec = _REAL("NVDA", "HOLD", True)
    assert rec["gates"] == ["approval_pending", "stopout", "trend"]
    assert rec["gate"] == "approval_pending"
    assert rec["reason"].startswith("active approval already pending; 20.0 h after an exit")


def test_unreadable_pending_check_blocks_as_the_route_does(reads):
    reads["pending"] = RuntimeError("db down")
    rec = _REAL("NVDA", "WATCH", False)
    assert rec["approval_pending"] == {"read": "error: RuntimeError", "blocked": True}
    assert rec["gates"] == ["approval_pending"]
    assert rec["reason"] == "pending-approval check unreadable: RuntimeError"


def test_failed_exit_read_does_not_block(reads):
    reads["exit"] = RuntimeError("db down")
    rec = _REAL("NVDA", "WATCH", False)
    assert rec["stopout"]["read"] == "error: RuntimeError"
    assert rec["gate_would_block"] is False


def test_shadow_switches_off_disable_their_half_as_live(reads, monkeypatch):
    import config
    reads["exit"], reads["stock"], reads["market"] = _exit(5.0), _STOCK_DOWN, _MKT_DOWN
    monkeypatch.setattr(config, "STOPOUT_REENTRY_SHADOW_ENABLED", False)
    monkeypatch.setattr(config, "ENTRY_QUALITY_SHADOW_ENABLED", False)
    rec = _REAL("NVDA", "HOLD", True)
    assert rec["stopout"]["read"] == "shadow_off"
    assert rec["trend"] == {"read": "shadow_off", "blocked": False}
    assert rec["gate_would_block"] is False


def test_add_loser_listed_as_not_evaluated_when_enforced(reads, monkeypatch):
    import config
    monkeypatch.setattr(config, "ADD_LOSER_GATE_MODE", "enforce")
    assert _REAL("NVDA", "HOLD", True)["not_evaluated"] == ["rebuy_cooldown", "add_loser"]


def test_trend_raise_drops_the_entry_gate_blocks_as_live(reads, monkeypatch):
    reads["exit"] = _exit(5.0)

    def boom(*a, **k):
        raise ValueError("x")
    monkeypatch.setattr(crew, "_trend_gate_eval", boom)
    rec = _REAL("NVDA", "HOLD", True)
    assert rec["gate_error"] == "ValueError"
    assert rec["gate_would_block"] is False
    assert rec["stopout"]["blocked"] is True      # recorded, but the live gate lets it through


def test_never_raises(reads, monkeypatch):
    def boom(*a, **k):
        raise KeyError("x")
    monkeypatch.setattr(crew, "_stopout_gate_hit", boom)
    reads["exit"] = _exit(5.0)
    assert _REAL("NVDA", "HOLD", True) == {"version": crew.GATE_ROUTE_VERSION, "error": "KeyError"}


def test_writes_nothing(reads, monkeypatch):
    """No row, state, activity, counter or Telegram from the record."""
    import alerts
    import db
    calls = []
    for name in dir(db):
        if name.startswith(("log_", "set_", "insert", "update", "upsert", "record_", "incr",
                            "drain", "save", "store", "write")) and callable(getattr(db, name)):
            monkeypatch.setattr(db, name, lambda *a, _n=name, **k: calls.append(_n))
    monkeypatch.setattr(alerts, "_send", lambda *a, **k: calls.append("alerts._send"))
    for name in ("_log_route_exit", "_entry_gate_reclaim_record", "_would_be_sizing_record"):
        monkeypatch.setattr(crew, name, lambda *a, _n=name, **k: calls.append(_n))
    reads["pending"], reads["exit"] = True, _exit(5.0)
    reads["stock"], reads["market"] = _STOCK_DOWN, _MKT_DOWN
    rec = _REAL("NVDA", "HOLD", True)
    assert rec["gates"] == ["approval_pending", "stopout", "trend"]
    assert calls == []


@pytest.mark.parametrize("hours,stock,market,trend_on", list(itertools.product(
    (None, 5.0, 114.0, 300.0), ("down", "up"), ("down", "up", "none"), (True, False))))
def test_same_decision_and_reason_as_the_live_entry_gate(reads, monkeypatch, hours, stock,
                                                         market, trend_on):
    """The live _entry_gate on an ADD, on the records its shadows would hand
    it, against this record on a non-buy verdict of the same name (a buy
    verdict is left to the route). The live gate's inputs
    (_stopout_reentry_shadow: None with no exit, else the exit with read ok;
    _entry_quality_shadow: the trend check)."""
    import config
    monkeypatch.setattr(config, "ENTRY_TREND_GATE_ENABLED", trend_on)
    monkeypatch.setattr(config, "ENTRY_TREND_GATE_MARKET_TICKER", "" if market == "none" else "SPY")
    reads["exit"] = _exit(hours)
    reads["stock"] = _STOCK_DOWN if stock == "down" else _STOCK_UP
    reads["market"] = _MKT_DOWN if market == "down" else _MKT_UP
    exits = []
    monkeypatch.setattr(crew, "_log_route_exit", lambda t, kind, r, reason, row=None: exits.append(reason))
    monkeypatch.setattr(crew, "_would_be_sizing_record", lambda *a, **k: None)
    monkeypatch.setattr(crew, "_entry_gate_reclaim_record", lambda *a, **k: None)
    stop_rec = None if hours is None else {"read": "ok", **_exit(hours)}
    live = crew._entry_gate("NVDA", {"action": "ADD"}, stop_rec, crew._entry_trend_check("NVDA"))
    rec = _REAL("NVDA", "HOLD", True)
    assert rec["gate_would_block"] is live
    if live:
        assert exits[0] == "ADD skipped by the entry gate: " + rec["reason"]
    else:
        assert rec["reason"] is None


def _analyze(record, held=True, record_fn=None):
    reply = json.dumps({
        "action": "ADD", "conviction": 7, "thesis_strength": 4, "catalyst_quality": 4,
        "valuation_risk_reward": 4, "data_completeness": 4, "thesis_bucket": "Accelerator",
        "thesis_summary": "test", "expectation_gap": {},
        "catalyst": {"event": "earnings", "date": "2026-12-20", "is_priced_in": False},
        "valuation": {}, "expected_return_pct": 8.0,
        "upside_downside_ratio": 3.0, "key_risks": [], "pass_to_risk": True,
        "reasoning": "per Q3 fundamentals, revenue grew 30%",
        "sources": [{"type": "news", "detail": "a"}, {"type": "fundamentals_data", "detail": "b"}],
    })
    order, sent = [], []

    def _call(prompt, *a, **k):
        order.append("call")
        sent.append(prompt)
        return reply

    def _record(*a, **k):
        order.append("record")
        record.append((a, k))
        if record_fn is not None:
            return record_fn(*a, **k)
        return {"version": 1, "gate_would_block": True, "gates": ["stopout"]}
    patches = [
        patch("agents.analyst._call_ollama", side_effect=_call),
        patch("agents.crew._gate_route_record", side_effect=_record),
        patch("knowledge_loader.load_thesis", return_value=""),
        patch("knowledge_loader.load_philosophy", return_value=""),
        patch("agents.market_regime.get_cached_regime",
              return_value={"regime": "Neutral", "score": 50, "reasoning": ""}),
        patch("agents.chase_risk.compute_chase_risk", return_value=None),
        patch("agents.price_action.compute_price_action", return_value=None),
        patch("agents.price_action.compute_trend_template", return_value=None),
        patch("db.get_fundamentals", return_value={"market_cap": 1_000_000_000}),
        patch("db.get_latest_signal_for", return_value=None),
        patch("db.get_conviction_calibration", return_value=[]),
        patch("feed.emit"),
    ]
    candidate = {"ticker": "NVDA", "role": "Accelerator", "tier": "Watch", "sector": "Semis",
                 "held": held}
    with ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        log_signal = stack.enter_context(patch("db.log_signal", return_value=7))
        from agents.analyst import analyze
        result = analyze(candidate, situation_brief="brief")
    return result, log_signal, order, sent


def test_analyst_records_it_after_the_call_on_the_verdict_row_only():
    record = []
    result, log_signal, order, _ = _analyze(record)
    assert order == ["call", "record"]
    args, _ = record[0]
    assert args[0] == "NVDA"
    assert args[1] == "ADD"
    assert args[2] is True
    assert "held" in args[3]
    verdict = log_signal.call_args_list[0].kwargs
    assert verdict["decision"]["gate_route"] == {"version": 1, "gate_would_block": True,
                                                 "gates": ["stopout"]}
    assert "gate_route" not in verdict["provenance"]
    assert "gate_route" not in result["provenance"]
    assert "gate_route" not in result


def test_analyst_unheld_name_passes_held_false():
    record = []
    _analyze(record, held=False)
    assert record[0][0][2] is False


def test_the_prompt_is_the_same_whatever_the_record_returns():
    _, _, _, sent_block = _analyze([])
    _, _, _, sent_none = _analyze([], record_fn=lambda *a, **k: None)
    assert sent_block == sent_none
    assert len(sent_block) == 1


def test_a_raising_record_still_writes_the_verdict():
    def boom(*a, **k):
        raise RuntimeError("x")
    result, log_signal, _, _ = _analyze([], record_fn=boom)
    assert log_signal.call_args_list[0].kwargs["decision"]["gate_route"] == {"error": "RuntimeError"}
    assert result["action"] == "ADD"


# ── readout ─────────────────────────────────────────────────────────────────

def _ro():
    import importlib.util
    import os
    path = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                        "scripts", "gate_route_readout.py")
    spec = importlib.util.spec_from_file_location("gate_route_readout", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _vrow(hour, ticker, action, gate_route, minutes=2.0, live_blocked=False, day=24,
          live_gate=None):
    from datetime import datetime
    from zoneinfo import ZoneInfo
    ts = datetime(2026, 11, day, hour, 0, tzinfo=ZoneInfo("America/New_York"))
    return {"ticker": ticker, "timestamp": ts, "action": action,
            "duration_ns": int(minutes * 6e10), "gate_route": gate_route,
            "live_blocked": live_blocked, "live_gate": live_gate}


_BLOCK_HELD = {"evaluated": True, "gate_would_block": True, "gate": "stopout", "held": True,
               "would_skip": False, "would_reroute": True}
_BLOCK_UNHELD = {"evaluated": True, "gate_would_block": True, "gate": "trend", "held": False,
                 "would_skip": True, "would_reroute": False}
_CLEAR = {"evaluated": True, "gate_would_block": False, "gate": None, "held": True}
_BUY_HELD = {"evaluated": False, "basis": "route", "held": True}
_BUY_UNHELD = {"evaluated": False, "basis": "route", "held": False}


def test_readout_counts_calls_and_minutes_per_day():
    ro = _ro()
    rows = [_vrow(9, "NVDA", "ADD", _BUY_HELD, live_blocked=True, live_gate="stopout"),
            _vrow(9, "NVDA", "ADD", _BUY_HELD, minutes=1.0),            # passed or stopped earlier
            _vrow(10, "NVDA", "HOLD", _BLOCK_HELD, minutes=1.5),
            _vrow(10, "AVGO", "OPEN", _BUY_UNHELD, live_blocked=True, live_gate="trend"),
            _vrow(11, "AVGO", "WATCH", _BLOCK_UNHELD),
            _vrow(12, "ANET", "HOLD", _CLEAR),
            _vrow(12, "ANET", "TRIM", {"evaluated": False, "basis": "sell", "held": True}, minutes=3.0),
            _vrow(13, "IONQ", "HOLD", None),
            _vrow(14, "IONQ", "HOLD", {"version": 1, "error": "KeyError"}),
            _vrow(9, "NVDA", "ADD", None, live_blocked=True, live_gate="stopout", day=23)]
    s = ro.summarise(rows)
    d = s["days"]["2026-11-24"]
    assert d["verdicts"] == {"n": 9, "min": pytest.approx(17.5)}
    assert d["sell_basis"] == {"n": 1, "min": pytest.approx(3.0)}
    assert d["recorded"]["n"] == 3
    assert d["route_basis"] == {"n": 3, "min": pytest.approx(5.0)}
    assert d["unrecorded"]["n"] == 1
    assert d["record_error"]["n"] == 1
    assert d["would_block"] == {"n": 4, "min": pytest.approx(7.5)}
    assert d["would_reroute"] == {"n": 2, "min": pytest.approx(3.5)}
    assert d["would_skip"] == {"n": 2, "min": pytest.approx(4.0)}
    assert d["live_blocked"]["n"] == 2
    assert d["by_gate"]["stopout (route row)"]["n"] == 1
    assert d["by_gate"]["stopout (record)"]["n"] == 1
    assert d["by_gate"]["trend (route row)"]["n"] == 1
    assert d["by_gate"]["trend (record)"]["n"] == 1
    assert s["days"]["2026-11-23"]["live_blocked"]["n"] == 1
    assert s["days"]["2026-11-23"]["unrecorded"]["n"] == 1
    assert s["days"]["2026-11-23"]["would_block"]["n"] == 0
    assert s["tickers"][("2026-11-24", "NVDA")]["actions"] == {"ADD": 1, "HOLD": 1}
    assert s["tickers"][("2026-11-24", "AVGO")]["held"] == {False}


def test_route_gate_reads_the_route_rows_first_blocking_gate():
    ro = _ro()
    assert ro.route_gate("ROUTE_APPROVAL_PENDING", None, None, None) == "approval_pending"
    assert ro.route_gate("ENTRY_GATE_BLOCKED", "true", "true", None) == "stopout"
    assert ro.route_gate("ENTRY_GATE_BLOCKED", "false", "true", None) == "trend"
    assert ro.route_gate("ENTRY_GATE_BLOCKED", None, "false", "true") == "add_loser"
    assert ro.route_gate("ENTRY_GATE_BLOCKED", None, None, None) == "entry_gate"


def test_readout_renders_facts_only():
    ro = _ro()
    text = ro.render(ro.summarise([_vrow(9, "NVDA", "HOLD", _BLOCK_HELD)]), "Per ET day")
    assert ("| 2026-11-24 | 1 / 2.0 | 1 / 2.0 | 0 / 0.0 | 0 / 0.0 | 0 / 0.0 | 0 / 0.0 | 1 / 2.0 "
            "| 0 / 0.0 | 1 / 2.0 | 0 / 0.0 |") in text
    assert "| 2026-11-24 | stopout (record) | 1 / 2.0 |" in text
    assert "| 2026-11-24 | NVDA | yes | 1 / 2.0 | HOLD 1 |" in text
    for word in ("recommend", "should", "threshold of", "$"):
        assert word not in text


def test_readout_refuses_any_port_but_the_pooler(monkeypatch, capsys):
    ro = _ro()
    fetched = []
    monkeypatch.setattr(ro, "_fetch", lambda *a, **k: fetched.append(a) or [])
    monkeypatch.delenv("SUPABASE_PORT", raising=False)
    assert ro.main([]) == 2
    assert "SUPABASE_PORT=6543" in capsys.readouterr().err
    monkeypatch.setenv("SUPABASE_PORT", "5432")
    assert ro.main([]) == 2
    assert fetched == []
    monkeypatch.setenv("SUPABASE_PORT", "6543")
    monkeypatch.setattr(ro, "_git_head", lambda: "test")
    assert ro.main(["--since", "2026-11-24", "--until", "2026-11-25"]) == 0
    assert len(fetched) == 1


def test_readout_fetch_is_read_only_and_rolls_back(monkeypatch):
    import db
    from datetime import date, datetime
    ro = _ro()
    sql, done = [], []

    class Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, q, args=None):
            sql.append(q)

        def fetchall(self):
            if "entry_gate'->'stopout'" in sql[-1]:
                return [("abc", "ENTRY_GATE_BLOCKED", "true", "true", None),
                        ("abc", "ROUTE_APPROVAL_PENDING", None, None, None)]
            return [(1, "NVDA", datetime(2026, 11, 24, 15, tzinfo=ro.NY), "ADD",
                     "120000000000", _BUY_HELD, "abc"),
                    (2, "AVGO", datetime(2026, 11, 24, 16, tzinfo=ro.NY), "OPEN",
                     "60000000000", _BUY_UNHELD, "def")]

    class Conn:
        def cursor(self):
            return Cur()

        def rollback(self):
            done.append("rollback")
    monkeypatch.setattr(db, "_get_conn", lambda: Conn())
    monkeypatch.setattr(db, "_put_conn", lambda c: done.append("put"))
    rows = ro._fetch(date(2026, 11, 24), date(2026, 11, 25), "live", None)
    assert sql[0] == "SET TRANSACTION READ ONLY"
    assert sql[1].startswith("SET LOCAL statement_timeout")
    assert not any(w in q.upper() for q in sql for w in ("INSERT", "UPDATE ", "DELETE", "UPSERT"))
    assert done == ["rollback", "put"]
    assert rows[0]["live_blocked"] is True
    assert rows[0]["live_gate"] == "stopout"          # the first route row for the verdict
    assert rows[1]["live_blocked"] is False
    assert rows[1]["live_gate"] is None


# ── db.statement_bound ──────────────────────────────────────────────────────

class _FakeConn:
    def __init__(self, raise_on=None):
        self.sql, self.rolled, self.raise_on = [], 0, raise_on

    def cursor(self):
        conn = self

        class Cur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, q, args=None):
                conn.sql.append((q, args))
                if conn.raise_on and conn.raise_on in q:
                    raise RuntimeError("canceling statement due to statement timeout")

            def fetchone(self):
                return None

            def fetchall(self):
                return []
        return Cur()

    def rollback(self):
        self.rolled += 1


@pytest.fixture
def fake_conn(monkeypatch):
    import db
    holder = {}

    def _get():
        holder["conn"] = _FakeConn(holder.get("raise_on"))
        return holder["conn"]
    monkeypatch.setattr(db, "_get_conn", _get)
    monkeypatch.setattr(db, "_put_conn", lambda c: None)
    return holder


def _real_db_funcs():
    """db's own has_active_approval and get_last_broker_exit (conftest
    replaces get_last_broker_exit with a stub)."""
    import ast
    import db
    import inspect
    src = inspect.getsource(db)
    tree = ast.parse(src)
    ns = dict(db.__dict__)
    for n in tree.body:
        if isinstance(n, ast.FunctionDef) and n.name in ("has_active_approval", "get_last_broker_exit"):
            exec(ast.get_source_segment(src, n), ns)
    return ns["has_active_approval"], ns["get_last_broker_exit"]


def test_unbounded_reads_are_unchanged(fake_conn):
    has_active, last_exit = _real_db_funcs()
    assert has_active("NVDA", strict=True) is False
    assert not any("statement_timeout" in q for q, _ in fake_conn["conn"].sql)
    assert fake_conn["conn"].rolled == 0
    assert last_exit("NVDA", 10, strict=True) is None
    assert not any("statement_timeout" in q for q, _ in fake_conn["conn"].sql)
    assert fake_conn["conn"].rolled == 0


def test_bounded_reads_set_the_timeout_and_roll_back(fake_conn):
    import db
    has_active, last_exit = _real_db_funcs()
    with db.statement_bound(900):
        assert has_active("NVDA", strict=True) is False
        assert fake_conn["conn"].sql[0] == ("SET LOCAL statement_timeout = %s", (900,))
        assert fake_conn["conn"].rolled == 1
        assert last_exit("NVDA", 10, strict=True) is None
        assert fake_conn["conn"].sql[0] == ("SET LOCAL statement_timeout = %s", (900,))
        assert fake_conn["conn"].rolled == 1
    assert db._STATEMENT_BOUND.get() is None


def test_a_timed_out_bounded_read_raises_when_strict(fake_conn):
    import db
    has_active, _ = _real_db_funcs()
    fake_conn["raise_on"] = "pending_approvals"
    with db.statement_bound(900):
        with pytest.raises(RuntimeError):
            has_active("NVDA", strict=True)
    assert fake_conn["conn"].rolled == 1


def test_a_bounded_failure_logs_a_marked_warning_and_an_unbounded_one_the_old_error(fake_conn,
                                                                                   caplog):
    import logging
    import db
    has_active, last_exit = _real_db_funcs()
    fake_conn["raise_on"] = "SELECT"
    with caplog.at_level(logging.WARNING):
        with db.statement_bound(900):
            assert has_active("NVDA") is False
            assert last_exit("NVDA", 10) is None
        has_active("NVDA")
        last_exit("NVDA", 10)
    got = [(r.levelname, r.getMessage().split(":")[0]) for r in caplog.records]
    assert got == [("WARNING", "has_active_approval failed (gate_route shadow, bounded)"),
                   ("WARNING", "get_last_broker_exit failed (gate_route shadow, bounded)"),
                   ("ERROR", "has_active_approval failed"),
                   ("ERROR", "get_last_broker_exit failed")]
