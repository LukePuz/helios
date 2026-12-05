"""scripts/plan_breakout_entry_readout.py on fixture plans, bars, creator
verdicts and BUY rows (no DB): breakout / no breakout, a stop touch before
the breakout, a breakout after closed_at, pending horizons, SPY excess, the
paired comparisons, plans without an add_trigger, the verdict session, and
the markdown (no prices, header note, read-only fetch)."""
import importlib.util
import inspect
import os
import re
from collections import Counter
from datetime import date, datetime, timedelta, timezone

_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                     "scripts", "plan_breakout_entry_readout.py")
_spec = importlib.util.spec_from_file_location("plan_breakout_entry_readout", _PATH)
pbe = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pbe)

NY = pbe.NY
UTC = timezone.utc


def _days(start, n):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


DAYS = _days(date(2026, 11, 2), 30)   # Mon 11-02 onward


def _bar(d, close, low=None, high=None):
    return {"date": d, "close": close, "low": close - 2 if low is None else low,
            "high": close + 1 if high is None else high}


def _spy(n=30, start=500.0, step=1.0):
    return [_bar(d, start + i * step) for i, d in enumerate(DAYS[:n])]


def _et(d, h, m=0):
    return datetime(d.year, d.month, d.day, h, m, tzinfo=NY)


def _plan(pid=1, ticker="ABC", entry=100.0, trig=110.0, stop=90.0, created=None, closed=None,
          horizon=date(2027, 1, 31), source="analyst", levels="ladder"):
    return {"id": pid, "ticker": ticker, "status": "active", "source": source,
            "created_at": created or _et(DAYS[0], 9),   # before the open: DAYS[0] is session 0
            "closed_at": closed, "entry_price": entry, "horizon_end": horizon,
            "structural_stop": stop, "add_trigger": trig, "levels_source": levels}


# ABC closes 101, 103, 108, then 111 on DAYS[3] (the breakout, index 3),
# then +1 a session. Lows close - 2 (never at the 90 stop).
ABC_CLOSES = [101.0, 103.0, 108.0] + [111.0 + i for i in range(27)]
ABC = [_bar(d, c) for d, c in zip(DAYS, ABC_CLOSES)]
NOT_HELD = {1: (9, False), 2: (10, False), 3: (11, False), 4: (12, False), 5: (13, False)}


def test_breakout_first_close_at_or_above_trigger():
    bo = pbe.find_breakout(_plan(), ABC, DAYS[-1])
    assert bo == {"state": "broke out", "date": DAYS[3], "index": 3}
    # A close exactly at add_trigger counts; a high above it alone does not.
    bars = [_bar(DAYS[0], 101.0, high=125.0), _bar(DAYS[1], 110.0)] + ABC[2:]
    assert pbe.find_breakout(_plan(), bars, DAYS[-1])["index"] == 1


def test_no_breakout_states():
    flat = [_bar(d, 105.0) for d in DAYS[:5]]
    assert pbe.find_breakout(_plan(), flat, DAYS[4])["state"] == "not broken out yet"
    assert pbe.find_breakout(_plan(horizon=DAYS[4]), flat, DAYS[4])["state"] == "no breakout"
    assert pbe.find_breakout(_plan(closed=_et(DAYS[4], 12)), flat, DAYS[4])["state"] \
        == "no breakout"
    assert pbe.find_breakout(_plan(), [], None)["state"] == "no sessions yet"
    same_day = _plan(created=_et(DAYS[0], 10), closed=_et(DAYS[0], 11))
    assert pbe.find_breakout(same_day, flat, DAYS[4])["state"] == "no in-force session"
    nan = [_bar(DAYS[0], float("nan"))] + ABC[1:]
    assert pbe.find_breakout(_plan(), nan, DAYS[-1])["state"] == "non-finite"


def test_breakout_after_closed_at_does_not_count():
    p = _plan(closed=_et(DAYS[2], 15))     # closed 11-04; the breakout close is 11-05
    assert pbe.find_breakout(p, ABC, DAYS[-1]) == {"state": "no breakout", "date": None,
                                                   "index": None}
    recs = pbe.analyse([p], {"ABC": ABC, "SPY": _spy()}, NOT_HELD, [], [])
    assert recs[0]["bo_state"] == "no breakout" and recs[0]["b"] == {}
    # Created mid-session on DAYS[0]: that session is left out, index shifts.
    late = pbe.find_breakout(_plan(created=_et(DAYS[0], 10)), ABC, DAYS[-1])
    assert late == {"state": "broke out", "date": DAYS[3], "index": 2}


def test_stop_touch_before_same_and_ever():
    bars = list(ABC)
    bars[1] = _bar(DAYS[1], 103.0, low=89.0)        # touch on session 1, before the breakout
    st = pbe.stop_touch(_plan(), bars, 3)
    assert st == {"state": "touched", "index": 1, "date": DAYS[1], "before": True,
                  "same": False}
    same = list(ABC)
    same[3] = _bar(DAYS[3], 111.0, low=90.0)        # low at the stop on the breakout session
    st = pbe.stop_touch(_plan(), same, 3)
    assert st["before"] is False and st["same"] is True
    after = list(ABC)
    after[6] = _bar(DAYS[6], 114.0, low=80.0)       # after the breakout: ever, not before
    st = pbe.stop_touch(_plan(), after, 3)
    assert st["state"] == "touched" and st["index"] == 6 and st["before"] is False
    # No breakout: before is None; never touched.
    st = pbe.stop_touch(_plan(), ABC, None)
    assert st["state"] == "not touched" and st["before"] is None
    assert pbe.stop_touch(_plan(stop=None), ABC, 3)["state"] == "no stop"
    assert pbe.stop_touch(_plan(stop=float("inf")), ABC, 3)["state"] == "non-finite"
    nan_low = [dict(ABC[0], low=float("nan"))] + ABC[1:]
    assert pbe.stop_touch(_plan(), nan_low, 3)["state"] == "non-finite"
    # Counted in the summary.
    recs = pbe.analyse([_plan()], {"ABC": bars, "SPY": _spy()}, NOT_HELD, [], [])
    s = pbe.summary(recs)
    assert s["broke"] == 1 and s["stop_before"] == 1 and s["stop_same"] == 0


def test_verdict_session():
    cal = DAYS[:10]
    assert pbe.verdict_session(_et(DAYS[0], 9), cal) == DAYS[0]
    assert pbe.verdict_session(_et(DAYS[0], 15, 59), cal) == DAYS[0]
    assert pbe.verdict_session(_et(DAYS[0], 16), cal) == DAYS[1]       # at the close: next
    assert pbe.verdict_session(_et(date(2026, 11, 7), 11), cal) == DAYS[5]   # Sat -> Mon
    assert pbe.verdict_session(_et(DAYS[9], 17), cal) is None          # next close not cached


def test_forward_returns_spy_excess_and_paired():
    spy = _spy()
    recs = pbe.analyse([_plan()], {"ABC": ABC, "SPY": spy}, NOT_HELD, [], [])
    r = recs[0]
    assert r["trigger_pct"] == 10.0 and r["verdict_session"] == DAYS[0].isoformat()
    assert r["bo_date"] == DAYS[3].isoformat() and r["bo_session"] == 3
    c = {b["date"]: b["close"] for b in ABC}
    sc = {b["date"]: b["close"] for b in spy}

    def fwd(b, e):
        raw = (c[e] / c[b] - 1) * 100
        sp = (sc[e] / sc[b] - 1) * 100
        return {"state": "ok", "raw": round(raw, 2), "spy": round(sp, 2),
                "excess": round(raw - sp, 2)}

    assert r["a"][5] == fwd(DAYS[0], DAYS[5])
    assert r["b"][5] == fwd(DAYS[3], DAYS[8])
    assert r["a_matched"][5] == fwd(DAYS[0], DAYS[8])     # a held to b's 5th session
    assert r["b"][20] == fwd(DAYS[3], DAYS[23])
    s = pbe.summary(recs)
    assert s["h"][5]["same_len"] == [round(r["b"][5]["excess"] - r["a"][5]["excess"], 2)]
    assert s["h"][5]["same_end"] == [round(r["b"][5]["excess"] - r["a_matched"][5]["excess"], 2)]
    # Hand check of one value: same-end at 5.
    raw_b = (116 / 111 - 1) * 100
    spy_b = (508 / 503 - 1) * 100
    raw_a = (116 / 101 - 1) * 100
    spy_a = (508 / 500 - 1) * 100
    assert s["h"][5]["same_end"][0] == round(round(raw_b - spy_b, 2) - round(raw_a - spy_a, 2), 2)


def test_pending_horizons():
    spy = _spy(n=10)
    recs = pbe.analyse([_plan()], {"ABC": ABC[:10], "SPY": spy}, NOT_HELD, [], [])
    r = recs[0]
    assert r["a"][5]["state"] == "ok" and r["a"][10]["state"] == "pending"
    assert r["b"][5]["state"] == "ok" and r["b"][10]["state"] == "pending"
    assert r["a_matched"][5]["state"] == "ok" and r["a_matched"][10]["state"] == "pending"
    s = pbe.summary(recs)
    assert s["h"][10]["b_states"] == Counter({"pending": 1})
    assert s["h"][20]["a_states"] == Counter({"pending": 1})
    assert s["h"][10]["same_len"] == [] and s["h"][10]["same_end"] == []
    # Verdict close not cached yet: all a legs pending.
    late = _plan(created=_et(DAYS[9], 17))
    r2 = pbe.analyse([late], {"ABC": ABC[:10], "SPY": spy}, NOT_HELD, [], [])[0]
    assert r2["verdict_session"] is None and r2["a"][5]["state"] == "pending"
    assert r2["bo_state"] == "no sessions yet"


def test_plans_without_add_trigger_counted_not_dropped():
    plans = [_plan(pid=1, trig=None, levels=None), _plan(pid=2, trig=None, levels="analyst_only"),
             _plan(pid=3, trig=None, levels="ladder"), _plan(pid=4, trig=95.0),
             _plan(pid=5, entry=None)]
    assert [pbe.trigger_reason(p) for p in plans] == [
        "no levels compiled", "no ladder", "no resistance rung", "trigger at or below entry",
        "entry missing"]
    assert pbe.trigger_reason(_plan(trig=float("nan"))) == "trigger non-finite"
    assert pbe.trigger_reason(_plan()) is None
    recs = pbe.analyse(plans, {"ABC": ABC, "SPY": _spy()}, NOT_HELD, [], [])
    assert len(recs) == 5 and all(r["bo_state"] is None for r in recs)
    s = pbe.summary(recs)
    assert s["scored"] == 5 and s["usable"] == 0
    assert s["reasons"]["no ladder"] == 1 and sum(s["reasons"].values()) == 5
    text = _render(recs, {"ABC": ABC, "SPY": _spy()})
    assert "Without one (counted, not scored): no levels compiled 1, no ladder 1" in text
    assert "| 3 | ABC | active |" in text and "| ladder | no resistance rung |" in text
    assert "| NULL | no levels compiled |" in text


def test_held_at_creation_and_held_seed_excluded():
    plans = [_plan(pid=1), _plan(pid=2), _plan(pid=3, source="held_seed")]
    recs = pbe.analyse(plans, {"ABC": ABC, "SPY": _spy()}, {1: (9, False), 2: (10, True)},
                       [], [])
    assert [r["plan_id"] for r in recs] == [1, 2]
    assert recs[1]["held"] is True and recs[1]["trigger_reason"] is None
    s = pbe.summary(recs)
    assert s["held"] == 1 and s["usable"] == 1


def test_actual_buy_vs_breakout():
    buys = [{"trade_id": 7, "ticker": "ABC", "timestamp": _et(DAYS[1], 11), "price": 103.5,
             "price_source": "fill"}]
    r = pbe.analyse([_plan()], {"ABC": ABC, "SPY": _spy()}, NOT_HELD, [], buys)[0]
    assert r["buy_id"] == 7 and r["buy_vs_breakout"] == "before"
    assert r["actual"][5]["state"] == "ok"
    late = [dict(buys[0], timestamp=_et(DAYS[3], 11))]
    assert pbe.analyse([_plan()], {"ABC": ABC, "SPY": _spy()}, NOT_HELD, [],
                       late)[0]["buy_vs_breakout"] == "same day"


def _render(recs, bars):
    return pbe.render(recs, "live", date(2026, 10, 28), date(2026, 12, 6), "abc1234",
                      datetime(2026, 12, 5, 12, tzinfo=UTC), DAYS[-1], pbe.EZ.bar_issues(bars),
                      pbe.EZ.split_step_flags(bars), set(bars))


def test_render_no_prices_and_header():
    plans = [_plan(pid=1, entry=101.37, trig=113.29, stop=91.73),
             _plan(pid=2, ticker="XYZ", entry=133.71, trig=147.13, stop=121.67),
             _plan(pid=3, ticker="XYZ", entry=133.71, trig=None, levels="analyst_only")]
    abc = [_bar(d, c + 0.17) for d, c in zip(DAYS, [101.0, 103.0, 108.0]
                                              + [114.0 + i for i in range(27)])]
    xyz = [_bar(d, 139.43) for d in DAYS]
    buys = [{"trade_id": 7, "ticker": "ABC", "timestamp": _et(DAYS[3], 11), "price": 104.83,
             "price_source": "fill"}]
    bars = {"ABC": abc, "XYZ": xyz, "SPY": _spy(start=512.61), "SNDK": []}
    recs = pbe.analyse(plans, bars, NOT_HELD, [], buys)
    text = _render(recs, bars)
    assert text.startswith("# Plan breakout-entry readout R-T2")
    assert "Engineering diagnostic, not a study result" in text
    assert "1 of 2 (insufficient)" in text and "insufficient (n=1)" in text
    assert "SNDK in the bars" in text
    for price in ("101.37", "113.29", "91.73", "133.71", "147.13", "121.67", "139.43",
                  "104.83", "512.61", "101.17", "114.17", "$"):
        assert price not in text
    assert not re.search(r"\bshares?\b", text)
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.startswith("|---"):
            assert line.count("|") == lines[i - 1].count("|")
            j = i + 1
            while j < len(lines) and lines[j].startswith("|"):
                assert lines[j].count("|") == line.count("|")
                j += 1
    for r in recs:
        assert not {"entry_price", "add_trigger", "structural_stop", "price", "close",
                    "t1", "t2"} & set(r)


def test_fetch_is_read_only_with_timeout():
    src = inspect.getsource(pbe.main)
    assert "SET TRANSACTION READ ONLY" in src and "statement_timeout" in src
    assert "rollback()" in src
    sql = pbe._PLANS_SQL + pbe.EZ._CREATORS_SQL + pbe.EZ._LOTS_SQL + pbe.EZ._BUYS_SQL
    for word in ("INSERT", "UPDATE ", "DELETE", "ALTER"):
        assert word not in sql + src


def test_main_refuses_wrong_port_and_quiet_window(monkeypatch):
    monkeypatch.setenv("SUPABASE_PORT", "5432")
    assert pbe.main([]) == 2
    monkeypatch.setenv("SUPABASE_PORT", "6543")
    assert pbe.main([], now=datetime(2026, 12, 4, 5, 0, tzinfo=NY)) == 2
