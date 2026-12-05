"""scripts/plan_entry_zone_readout.py on fixture plans, bars, creator
verdicts, lots and BUY rows (no DB): zone entered / not entered, a touch
after closed_at, forward returns with pending horizons, SPY excess, the
actual-entry join, held at creation, a NaN bar, split-step flags, and the
markdown (no prices, header note, insufficient marks, read-only fetch)."""
import importlib.util
import inspect
import os
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone

_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "scripts", "plan_entry_zone_readout.py")
_spec = importlib.util.spec_from_file_location("plan_entry_zone_readout", _PATH)
pez = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pez)

NY = pez.NY
UTC = timezone.utc


def _days(start, n):
    """n weekdays from start."""
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


DAYS = _days(date(2026, 11, 2), 30)   # Mon 11-02 onward


def _bar(d, low, close=None, high=None):
    close = close if close is not None else low + 1
    return {"date": d, "low": low, "high": high if high is not None else close + 1,
            "close": close}


def _spy(n=30, start=500.0, step=1.0):
    return [_bar(d, start + i * step - 1, close=start + i * step) for i, d in enumerate(DAYS[:n])]


def _plan(pid=1, ticker="ABC", entry=100.0, created=None, closed=None,
          horizon=date(2027, 1, 31), source="analyst"):
    return {"id": pid, "ticker": ticker, "status": "active", "source": source,
            "created_at": created or datetime(2026, 11, 2, 14, 0, tzinfo=UTC),
            "closed_at": closed, "entry_price": entry, "horizon_end": horizon}


def _et(d, h, m=0):
    return datetime(d.year, d.month, d.day, h, m, tzinfo=NY)


# ABC: 11-02 / 11-03 above the zone (entry 100, zone 105), 11-04 low 104
# touches; closes rise 1 a session from 106 after.
ABC = ([_bar(DAYS[0], 107, close=110), _bar(DAYS[1], 106, close=108)]
       + [_bar(d, 104 if i == 0 else 106 + i, close=106 + i) for i, d in enumerate(DAYS[2:])])


def test_zone_entered_first_in_force_low():
    z = pez.find_zone_entry(_plan(), ABC, DAYS[-1])
    assert z == {"state": "entered", "date": DAYS[2], "index": 2}
    # Low exactly at entry x 1.05 counts.
    bars = [_bar(DAYS[0], 105.0, close=107)] + ABC[1:]
    assert pez.find_zone_entry(_plan(), bars, DAYS[-1])["index"] == 0


def test_zone_not_entered_and_states():
    high = [_bar(d, 120, close=121) for d in DAYS[:5]]
    assert pez.find_zone_entry(_plan(), high, DAYS[4])["state"] == "not entered yet"
    assert pez.find_zone_entry(_plan(horizon=DAYS[4]), high, DAYS[4])["state"] == "not entered"
    closed = _plan(closed=_et(DAYS[4], 12))
    assert pez.find_zone_entry(closed, high, DAYS[4])["state"] == "not entered"
    assert pez.find_zone_entry(_plan(entry=None), high, DAYS[4])["state"] == "entry missing"
    assert pez.find_zone_entry(_plan(entry=float("nan")), high, DAYS[4])["state"] == "non-finite"
    assert pez.find_zone_entry(_plan(), [], None)["state"] == "no sessions yet"
    # Superseded on its creation day: no in-force full session.
    same_day = _plan(created=_et(DAYS[0], 10), closed=_et(DAYS[0], 11))
    assert pez.find_zone_entry(same_day, high, DAYS[4])["state"] == "no in-force session"


def test_touch_after_closed_at_does_not_count():
    closed = _et(DAYS[1], 15)          # closed on 11-03; the touch is 11-04
    z = pez.find_zone_entry(_plan(closed=closed), ABC, DAYS[-1])
    assert z["state"] == "not entered" and z["date"] is None
    # Creation after the 11-02 open: that partial session is left out.
    late = pez.find_zone_entry(_plan(created=_et(DAYS[0], 10)), ABC, DAYS[-1])
    assert late["index"] == 1 and late["date"] == DAYS[2]


def test_nan_bar_makes_plan_non_finite_and_is_flagged():
    bars = [_bar(DAYS[0], float("nan"), close=110)] + ABC[1:]
    assert pez.find_zone_entry(_plan(), bars, DAYS[-1])["state"] == "non-finite"
    # A None low is missing: also not scored.
    bars2 = [{"date": DAYS[0], "low": None, "high": None, "close": None}] + ABC[1:]
    assert pez.find_zone_entry(_plan(), bars2, DAYS[-1])["state"] == "non-finite"
    issues = pez.bar_issues({"ABC": bars, "XYZ": bars2})
    assert issues["nonfinite"] == [("ABC", str(DAYS[0]))]
    assert issues["missing"] == [("XYZ", str(DAYS[0]))]
    recs = pez.analyse([_plan()], {"ABC": bars, "SPY": _spy()}, {1: (9, False)}, [], [])
    text = pez.render(recs, "live", date(2026, 10, 28), date(2026, 12, 6), "abc1234",
                      datetime(2026, 12, 5, 12, tzinfo=UTC), DAYS[-1],
                      issues, [], {"ABC", "SPY", "XYZ"})
    assert "Non-finite bars (NaN or infinite high/low/close, not dropped): 1; tickers: ABC" in text
    assert "missing high/low/close (not dropped): 1; tickers: XYZ" in text
    assert "non-finite 1" in text


def test_forward_returns_pending_and_spy_excess():
    cal = DAYS[:12]
    closes = {d: 100.0 + i for i, d in enumerate(cal)}
    bench = {d: 200.0 + 2 * i for i, d in enumerate(cal)}
    r = pez.zone_forward_return(closes[cal[2]], cal[2], closes, cal, bench, 5)
    raw = (107 / 102 - 1) * 100
    spy = (214 / 204 - 1) * 100
    assert r == {"state": "ok", "raw": round(raw, 2), "spy": round(spy, 2),
                 "excess": round(raw - spy, 2)}
    assert pez.zone_forward_return(closes[cal[2]], cal[2], closes, cal, bench, 10)["state"] \
        == "pending"
    # Ticker missing the end bar: bar missing, not pending.
    gap = {d: v for d, v in closes.items() if d != cal[7]}
    assert pez.zone_forward_return(102.0, cal[2], gap, cal, bench, 5)["state"] == "bar missing"
    nan = dict(closes)
    nan[cal[7]] = float("nan")
    assert pez.zone_forward_return(102.0, cal[2], nan, cal, bench, 5)["state"] == "non-finite"


def test_actual_entry_join_inside_plan_life():
    buys = [{"trade_id": 5, "ticker": "ABC", "timestamp": _et(DAYS[0], 8), "price": 99.0,
             "price_source": "fill"},           # before created_at (09:00 ET): out
            {"trade_id": 7, "ticker": "ABC", "timestamp": _et(DAYS[3], 11), "price": 105.5,
             "price_source": "fill"},
            {"trade_id": 6, "ticker": "XYZ", "timestamp": _et(DAYS[1], 11), "price": 50.0,
             "price_source": "fill"},           # other ticker: out
            {"trade_id": 8, "ticker": "ABC", "timestamp": _et(DAYS[5], 11), "price": 108.0,
             "price_source": "quote"}]
    assert pez.actual_entry(_plan(), buys)["trade_id"] == 7
    # A BUY after closed_at doesn't count.
    assert pez.actual_entry(_plan(closed=_et(DAYS[2], 12)), buys) is None
    # Non-finite price skipped.
    bad = [dict(buys[1], price=float("nan"))] + buys[3:]
    assert pez.actual_entry(_plan(), bad)["trade_id"] == 8

    spy = _spy()
    recs = pez.analyse([_plan()], {"ABC": ABC, "SPY": spy}, {1: (9, False)}, [], buys)
    r = recs[0]
    assert r["buy_id"] == 7 and r["buy_session"] == DAYS[3].isoformat()
    assert r["buy_source"] == "fill"
    abc_close = {b["date"]: b["close"] for b in ABC}
    spy_close = {b["date"]: b["close"] for b in spy}
    raw = (abc_close[DAYS[8]] / 105.5 - 1) * 100
    sp = (spy_close[DAYS[8]] / spy_close[DAYS[3]] - 1) * 100
    assert r["actual"][5] == {"state": "ok", "raw": round(raw, 2), "spy": round(sp, 2),
                              "excess": round(raw - sp, 2)}
    # 30 sessions cached: touch at index 2, so 20 sessions run to DAYS[22]: ok.
    assert r["zone"][20]["state"] == "ok"
    s = pez.summary(recs)
    assert s["both"] == 1 and len(s["h"][5]["paired"]) == 1
    assert s["h"][5]["paired"][0] == round(r["zone"][5]["excess"] - r["actual"][5]["excess"], 2)


def test_fill_after_last_cached_session_is_pending():
    cal = DAYS[:5]
    assert pez.fill_session(_et(DAYS[6], 11), cal) is None
    # Saturday 11-07 inside the cached calendar -> Friday 11-06.
    assert pez.fill_session(_et(date(2026, 11, 7), 11), DAYS[:8]) == DAYS[4]


def test_pending_horizons_counted():
    spy = _spy(n=10)
    recs = pez.analyse([_plan()], {"ABC": ABC[:10], "SPY": spy}, {1: (9, False)}, [], [])
    z = recs[0]["zone"]
    assert z[5]["state"] == "ok" and z[10]["state"] == "pending" and z[20]["state"] == "pending"
    s = pez.summary(recs)
    assert s["h"][10]["zone_states"] == Counter({"pending": 1})


def test_held_at_creation_basis_and_exclusions():
    created = datetime(2026, 11, 2, 14, 0, tzinfo=UTC)
    lots = [{"ticker": "ABC", "entry_date": created - timedelta(days=3), "exit_at": None,
             "orphaned_at": None}]
    # Creator flag wins; disagreement with lots is recorded.
    h = pez.held_at_creation(_plan(), {1: (9, False)}, lots)
    assert h == {"held": False, "basis": "creator flag", "creator_id": 9, "lots_held": True}
    # No creator: open lots decide.
    assert pez.held_at_creation(_plan(), {}, lots)["held"] is True
    closed_lot = [dict(lots[0], exit_at=created - timedelta(days=1))]
    assert pez.held_at_creation(_plan(), {}, closed_lot)["held"] is False
    orphan = [dict(lots[0], orphaned_at=created - timedelta(hours=1))]
    assert pez.held_at_creation(_plan(), {}, orphan)["held"] is False
    # creator_flags: REVISE reads new_plan_id, earliest wins.
    vs = [{"signal_id": 3, "timestamp": created, "relation": "REVISE", "new_plan_id": 2,
           "plan_id": 1, "held": True},
          {"signal_id": 1, "timestamp": created - timedelta(hours=1), "relation": "NEW_PLAN",
           "new_plan_id": None, "plan_id": 1, "held": False},
          {"signal_id": 4, "timestamp": created, "relation": "FOLLOW", "new_plan_id": None,
           "plan_id": 1, "held": True}]
    assert pez.creator_flags(vs) == {1: (1, False), 2: (3, True)}
    raw = [(1, created, "NEW_PLAN", None, "1", "false"), (2, created, "REVISE", "2", "1", None)]
    assert [v["held"] for v in pez.build_creators(raw)] == [False, None]
    # held_seed excluded; held plan kept but not scored.
    plans = [_plan(), _plan(pid=2), _plan(pid=3, source="held_seed")]
    recs = pez.analyse(plans, {"ABC": ABC, "SPY": _spy()}, {1: (9, False), 2: (10, True)}, [], [])
    assert [r["plan_id"] for r in recs] == [1, 2]
    assert recs[1]["held"] is True and recs[1]["state"] is None
    s = pez.summary(recs)
    # Plan 2's creator says held, no open lot: one disagreement.
    assert s["held"] == 1 and s["scored"] == 1 and s["disagree"] == 1


def test_split_step_flags():
    bars = {"SNDK": [_bar(DAYS[0], 99, close=100), _bar(DAYS[1], 49, close=50),
                     _bar(DAYS[2], 50, close=51)],
            "ABC": ABC[:4]}
    assert pez.split_step_flags(bars) == [("SNDK", str(DAYS[1]), 0.5)]


def test_render_no_prices_and_header():
    plans = [_plan(entry=101.37), _plan(pid=2, entry=133.71, ticker="XYZ")]
    xyz = [_bar(d, 150.29, close=151.43) for d in DAYS]
    buys = [{"trade_id": 7, "ticker": "ABC", "timestamp": _et(DAYS[3], 11), "price": 104.83,
             "price_source": "fill"}]
    abc = [dict(b, close=b["close"] + 0.17) for b in ABC]
    bars = {"ABC": abc, "XYZ": xyz, "SPY": _spy(start=512.61), "SNDK": []}
    recs = pez.analyse(plans, bars, {1: (9, False), 2: (10, False)}, [], buys)
    text = pez.render(recs, "live", date(2026, 10, 28), date(2026, 12, 6), "abc1234",
                      datetime(2026, 12, 5, 12, tzinfo=UTC), DAYS[-1], pez.bar_issues(bars),
                      pez.split_step_flags(bars), set(bars))
    assert "Engineering diagnostic, not a study result" in text
    assert "1 of 2 (insufficient)" in text
    assert "insufficient (n=1)" in text
    assert "SNDK in the bars" in text
    for price in ("101.37", "133.71", "150.29", "151.43", "104.83", "512.61", "106.17", "$"):
        assert price not in text
    assert not re.search(r"\bshares?\b", text)
    for line_i, line in enumerate(text.splitlines()):
        if line.startswith("|---"):
            assert line.count("|") == text.splitlines()[line_i - 1].count("|")
            body = text.splitlines()[line_i + 1]
            assert body.count("|") == line.count("|")
    # No price key leaks into the records (the --json output).
    for r in recs:
        assert not {"entry_price", "price", "close"} & set(r)


def test_fetch_is_read_only_with_timeout():
    src = inspect.getsource(pez.main)
    assert "SET TRANSACTION READ ONLY" in src and "statement_timeout" in src
    assert "rollback()" in src
    sql = pez._PLANS_SQL + pez._CREATORS_SQL + pez._LOTS_SQL + pez._BUYS_SQL
    for word in ("INSERT", "UPDATE ", "DELETE", "ALTER"):
        assert word not in sql + src


def test_main_refuses_wrong_port_and_quiet_window(monkeypatch):
    monkeypatch.setenv("SUPABASE_PORT", "5432")
    assert pez.main([]) == 2
    monkeypatch.setenv("SUPABASE_PORT", "6543")
    assert pez.main([], now=datetime(2026, 12, 4, 5, 0, tzinfo=NY)) == 2
