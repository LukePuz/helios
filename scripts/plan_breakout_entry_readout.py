"""Plan breakout-entry readout (R-T2): for analyst plans written while the
name was not held, compare entering at the verdict with entering on a
breakout through the plan's compiled add_trigger.

Engineering diagnostic (pilot phase), not a study result. It applies no rule
and no threshold; what any of it means for the entry logic is Luke's.
Percent, counts, ids, dates and labels only: no price, dollar figure or
share count is printed.

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \
        scripts/plan_breakout_entry_readout.py [--since 2026-10-28] \
        [--until 2026-12-06] [--env live] [--out FILE] [--json FILE]

Definitions (plans, held at creation, in-force sessions, the SPY calendar,
forward returns, horizon states, the actual-entry join, bar checks and the
DB safety setup are scripts/plan_entry_zone_readout.py's (R48), imported by
path; see its docstring):
  - Plans: trade_plans rows created in [--since, --until) (New York dates)
    in --env or with a NULL env; held_seed plans excluded; plans held at
    creation (creator verdict's provenance.plan.held, else open lots)
    excluded and counted.
  - add_trigger (agents/plans.py compile_plan): "a close above t1's band
    (breakout through resistance)", the band_high of the nearest
    resistance rung at least 1 ATR above the verdict's price, stored on the
    plan by _with_levels. Usable: finite, positive, and above entry_price.
    Plans without a usable one are counted by reason, never dropped:
    "no levels compiled" (levels_source NULL: no ladder read stored, or
    compiled before the level columns), "no ladder" (levels_source
    analyst_only), "no resistance rung" (levels_source ladder, add_trigger
    NULL: no rung at least 1 ATR above), "trigger non-finite", "entry
    missing", "trigger at or below entry".
  - Trigger % above entry: (add_trigger / entry_price - 1) x 100.
    entry_price is the verdict's price when the plan was written (no
    separate entry level, R48).
  - Breakout: the first in-force full session (R48's in-force sessions:
    full sessions from the first 09:30 ET open at or after created_at
    through horizon_end, dated on or before closed_at's New York date)
    whose daily close is at or above add_trigger. Session number 0-based
    (0 = first full session). A close that is missing, NaN or infinite at
    or before the breakout (any in-force session when none broke out)
    makes the plan "non-finite": not scored, counted. A creation session
    entered mid-session is not an in-force session, so its close is not a
    breakout; whether that session's close was already at or above
    add_trigger is counted separately (informational). Breakout states:
    broke out; no breakout (closed, or horizon ended on the cached bars);
    not broken out yet (open); no sessions yet; no in-force session;
    non-finite.
  - Stop touch: an in-force session whose daily low is at or below
    structural_stop. "Before the breakout": the first touch is on a
    session strictly earlier than the breakout session. A first touch on
    the breakout session itself is counted as "same session" (the daily bar
    cannot order the low and the close). "Ever": any in-force session
    (after the breakout too). A missing / non-finite low before the first
    touch (any in-force session when none touched) gives "non-finite";
    no positive finite structural_stop gives "no stop".
  - Verdict entry (a): the first regular-session close at or after
    created_at: the close of the SPY session on created_at's New York date
    when created before 16:00 ET, else the next SPY session's close (a
    plan written after the close, or on a non-session day, enters on the
    next close). Market-on-close at the verdict; it is not entry_price
    (the stock's move from the verdict's price to that close is outside
    the window). Early-close days are treated as 16:00 closes.
  - Breakout entry (b): the breakout session's close.
  - Forward return at h = 5, 10, 20 SPY sessions from a base session: (close
    at the h-th SPY session after it / base close - 1) x 100; SPY's the same
    way over the same sessions; excess = raw - SPY in points. Windows run
    past closed_at. Horizon states: ok, pending, bar missing, non-finite;
    only ok values are summarised.
  - Paired comparison, plans that broke out with both legs ok:
      same length:   b excess(h) - a excess(h). Each leg holds h sessions
                     from its own base, so the end dates differ by the
                     sessions from the verdict close to the breakout.
      same end date: b excess(h) - a excess to the same end session (the
                     h-th session after the breakout; a's leg is then
                     longer by the sessions to the breakout). Positive =
                     waiting for the breakout did better to that date.
  - Actual entry (R48's join): the earliest BUY on the ticker in --env
    from created_at, before closed_at, on or before horizon_end, with a
    finite positive price; shown with its timing against the breakout
    (before / same day / after, by New York date) and its forward excess.
  - n < 5 is marked insufficient.

Plans of one ticker overlap (revisions share bars), so they are not
independent. SUPABASE_PORT must be 6543; one read-only transaction with a
statement timeout, rolled back; no read between 04:50 and 05:12 ET.
Imports: db, scripts/plan_entry_zone_readout.py (and through it
plan_breach_followup_readout.py, plan_forward_readout.py) and the standard
library.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import subprocess
import sys
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone

HERE = os.path.dirname(os.path.abspath(__file__))


def _load_entry_zone():
    """scripts/plan_entry_zone_readout.py as a module, by path."""
    spec = importlib.util.spec_from_file_location(
        "plan_entry_zone_readout", os.path.join(HERE, "plan_entry_zone_readout.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


EZ = _load_entry_zone()
PB, PF = EZ.PB, EZ.PF
_fnum = EZ._fnum
NY, BENCH, HORIZONS, MIN_N = EZ.NY, EZ.BENCH, EZ.HORIZONS, EZ.MIN_N
REQUIRED_PORT, STATEMENT_TIMEOUT_MS = EZ.REQUIRED_PORT, EZ.STATEMENT_TIMEOUT_MS
DEFAULT_SINCE = EZ.DEFAULT_SINCE
H_STATES = EZ.H_STATES
SESSION_CLOSE = time(16, 0)
TRIGGER_REASONS = ("no levels compiled", "no ladder", "no resistance rung", "trigger non-finite",
                   "entry missing", "trigger at or below entry")
BO_STATES = ("broke out", "no breakout", "not broken out yet", "no sessions yet",
             "no in-force session", "non-finite")
STOP_STATES = ("touched", "not touched", "non-finite", "no stop")
NOTE = ("Engineering diagnostic, not a study result. Record-only: no rule or threshold is "
        "applied; whether entries should wait for a breakout is Luke's.")
_EMPTY_H = {"state": "pending", "raw": None, "spy": None, "excess": None}


# ---- trigger, breakout, stop --------------------------------------------

def trigger_reason(plan: dict) -> str | None:
    """None when the plan has a usable add_trigger, else the reason (module
    docstring). Pure."""
    trig = plan.get("add_trigger")
    if trig is not None and not PF._finite(trig):
        return "trigger non-finite"
    trig = _fnum(trig)
    if trig is None or trig <= 0:
        src = plan.get("levels_source")
        if src is None:
            return "no levels compiled"
        if src == "analyst_only":
            return "no ladder"
        return "no resistance rung"
    entry = _fnum(plan.get("entry_price"))
    if entry is None or entry <= 0:
        return "entry missing"
    if trig <= entry:
        return "trigger at or below entry"
    return None


def find_breakout(plan: dict, bars: list[dict], last_bar: date | None) -> dict:
    """{"state", "date", "index"}: the first in-force full session whose
    close is at or above add_trigger (module docstring). Pure."""
    none = {"date": None, "index": None}
    trig = _fnum(plan.get("add_trigger"))
    end = PF._day(plan.get("horizon_end"))
    over = plan.get("closed_at") is not None or (
        end is not None and last_bar is not None and last_bar >= end)
    in_force = PB._in_force_sessions(plan, bars)
    if not in_force:
        return {"state": "no in-force session" if over else "no sessions yet", **none}
    for i, b in enumerate(in_force):
        c = _fnum(b.get("close"))
        if c is None:
            return {"state": "non-finite", **none}
        if c >= trig:
            return {"state": "broke out", "date": b["date"], "index": i}
    return {"state": "no breakout" if over else "not broken out yet", **none}


def stop_touch(plan: dict, bars: list[dict], bo_index: int | None) -> dict:
    """{"state", "index", "date", "before", "same"}: the first in-force
    session whose low is at or below structural_stop, and whether it came
    strictly before the breakout session (before) or on it (same); both
    None without a breakout or without a touch result. Pure."""
    out = {"state": None, "index": None, "date": None, "before": None, "same": None}
    stop = plan.get("structural_stop")
    if stop is not None and not PF._finite(stop):
        return {**out, "state": "non-finite"}
    stop = _fnum(stop)
    if stop is None or stop <= 0:
        return {**out, "state": "no stop"}
    for i, b in enumerate(PB._in_force_sessions(plan, bars)):
        low = _fnum(b.get("low"))
        if low is None:
            return {**out, "state": "non-finite"}
        if low <= stop:
            out.update(state="touched", index=i, date=b["date"])
            break
    else:
        out["state"] = "not touched"
    if bo_index is not None:
        out["before"] = out["index"] is not None and out["index"] < bo_index
        out["same"] = out["index"] == bo_index
    return out


def verdict_session(created_at, cal: list[date]) -> date | None:
    """The SPY session whose close is the first at or after created_at
    (module docstring), or None when it is not cached yet. Pure."""
    t = PF._aware(created_at).astimezone(NY)
    d = t.date()
    if t.time() >= SESSION_CLOSE:
        d += timedelta(days=1)
    later = [c for c in cal if c >= d]
    return later[0] if later else None


def leg(closes: dict, base: date | None, cal: list[date], bench: dict, h: int) -> dict:
    """R48's forward return from the stock's close on `base`; a base not
    cached yet is pending, a base the stock has no bar on is bar missing."""
    if base is None:
        return dict(_EMPTY_H)
    if base not in closes:
        return {"state": "bar missing", "raw": None, "spy": None, "excess": None}
    return EZ.zone_forward_return(closes.get(base), base, closes, cal, bench, h)


def _ny_date(t) -> date | None:
    return EZ._ny_date(t)


def analyse(plans: list[dict], bars: dict, creators: dict, lots: list[dict],
            buys: list[dict]) -> list[dict]:
    """One record per non-held_seed plan. Records carry no price. Pure."""
    cal = sorted(b["date"] for b in bars.get(BENCH, []))
    bench = EZ._closes(bars.get(BENCH, []))
    last_bar = max((b["date"] for bs in bars.values() for b in bs), default=None)
    out = []
    for p in plans:
        if p.get("source") == "held_seed":
            continue
        tb = bars.get(p["ticker"], [])
        closes = EZ._closes(tb)
        h = EZ.held_at_creation(p, creators, lots)
        rec = {"plan_id": p["id"], "ticker": p["ticker"], "source": p.get("source"),
               "status": p.get("status"),
               "created": PF._aware(p["created_at"]).astimezone(NY).strftime("%Y-%m-%d %H:%M"),
               "held": h["held"], "held_basis": h["basis"], "creator_id": h["creator_id"],
               "lots_held": h["lots_held"], "levels_source": p.get("levels_source"),
               "trigger_reason": None, "trigger_pct": None, "verdict_session": None,
               "verdict_close_above": None, "bo_state": None, "bo_date": None,
               "bo_session": None, "stop_state": None, "stop_session": None,
               "stop_before": None, "stop_same": None, "a": {}, "b": {}, "a_matched": {},
               "buy_id": None, "buy_date": None, "buy_vs_breakout": None, "actual": {}}
        if h["held"]:
            out.append(rec)
            continue
        reason = trigger_reason(p)
        rec["trigger_reason"] = reason
        if reason is not None:
            out.append(rec)
            continue
        trig, entry = _fnum(p["add_trigger"]), _fnum(p["entry_price"])
        rec["trigger_pct"] = round((trig / entry - 1) * 100, 2)
        v = verdict_session(p["created_at"], cal)
        rec["verdict_session"] = v.isoformat() if v else None
        vc = _fnum(closes.get(v)) if v else None
        rec["verdict_close_above"] = (vc >= trig) if vc is not None else None
        bo = find_breakout(p, tb, last_bar)
        rec.update(bo_state=bo["state"], bo_session=bo["index"],
                   bo_date=bo["date"].isoformat() if bo["date"] else None)
        st = stop_touch(p, tb, bo["index"])
        rec.update(stop_state=st["state"], stop_session=st["index"], stop_before=st["before"],
                   stop_same=st["same"])
        rec["a"] = {hz: leg(closes, v, cal, bench, hz) for hz in HORIZONS}
        if bo["state"] == "broke out":
            b = bo["date"]
            rec["b"] = {hz: leg(closes, b, cal, bench, hz) for hz in HORIZONS}
            if v is not None and v in cal and b in cal:
                gap = cal.index(b) - cal.index(v)
                rec["a_matched"] = {hz: leg(closes, v, cal, bench, gap + hz) for hz in HORIZONS}
            else:
                rec["a_matched"] = {hz: (dict(_EMPTY_H) if v is None else
                                         {"state": "bar missing", "raw": None, "spy": None,
                                          "excess": None}) for hz in HORIZONS}
        buy = EZ.actual_entry(p, buys)
        if buy is not None:
            bd = _ny_date(buy["timestamp"])
            rec.update(buy_id=buy["trade_id"], buy_date=bd.isoformat())
            if bo["date"] is not None:
                rec["buy_vs_breakout"] = ("before" if bd < bo["date"] else
                                          "same day" if bd == bo["date"] else "after")
            else:
                rec["buy_vs_breakout"] = "no breakout"
            base = EZ.fill_session(buy["timestamp"], cal)
            rec["actual"] = {hz: (EZ.zone_forward_return(buy["price"], base, closes, cal, bench,
                                                         hz) if base is not None else dict(_EMPTY_H))
                             for hz in HORIZONS}
        out.append(rec)
    return out


# ---- summary and render -------------------------------------------------

def _ok(legs: list[dict], key: str = "excess") -> list[float]:
    return [x[key] for x in legs if x and x["state"] == "ok"]


def summary(recs: list[dict]) -> dict:
    """Counts and per-horizon value lists. Pure."""
    scored = [r for r in recs if not r["held"]]
    usable = [r for r in scored if r["trigger_reason"] is None]
    broke = [r for r in usable if r["bo_state"] == "broke out"]
    s = {"plans": len(recs), "held": sum(bool(r["held"]) for r in recs),
         "basis": Counter(r["held_basis"] for r in recs),
         "disagree": sum(r["held_basis"] == "creator flag" and r["held"] != r["lots_held"]
                         for r in recs),
         "scored": len(scored), "usable": len(usable),
         "reasons": Counter(r["trigger_reason"] for r in scored if r["trigger_reason"]),
         "bo_states": Counter(r["bo_state"] for r in usable), "broke": len(broke),
         "sessions": [float(r["bo_session"]) for r in broke],
         "trigger_pct": [r["trigger_pct"] for r in usable],
         "verdict_above": sum(r["verdict_close_above"] is True for r in usable),
         "stop_before": sum(r["stop_before"] is True for r in broke),
         "stop_same": sum(r["stop_same"] is True for r in broke),
         "stop_states": Counter(r["stop_state"] for r in usable),
         "stop_no_bo": sum(r["stop_state"] == "touched" for r in usable
                           if r["bo_state"] != "broke out"),
         "no_bo": sum(r["bo_state"] != "broke out" for r in usable),
         "bought": sum(r["buy_id"] is not None for r in usable),
         "buy_vs": Counter(r["buy_vs_breakout"] for r in usable if r["buy_id"] is not None),
         "h": {}}
    for hz in HORIZONS:
        a = [r["a"][hz] for r in usable]
        b = [r["b"][hz] for r in broke]
        am = [r["a_matched"][hz] for r in broke]
        act = [r["actual"][hz] for r in usable if r["buy_id"] is not None]
        same_len = [round(r["b"][hz]["excess"] - r["a"][hz]["excess"], 2) for r in broke
                    if r["b"][hz]["state"] == "ok" and r["a"][hz]["state"] == "ok"]
        same_end = [round(r["b"][hz]["excess"] - r["a_matched"][hz]["excess"], 2) for r in broke
                    if r["b"][hz]["state"] == "ok" and r["a_matched"][hz]["state"] == "ok"]
        s["h"][hz] = {"a_ex": _ok(a), "a_raw": _ok(a, "raw"), "a_states": Counter(x["state"] for x in a),
                      "b_ex": _ok(b), "b_raw": _ok(b, "raw"), "b_states": Counter(x["state"] for x in b),
                      "am_states": Counter(x["state"] for x in am),
                      "act_ex": _ok(act), "act_states": Counter(x["state"] for x in act),
                      "same_len": same_len, "same_end": same_end}
    return s


def _mm(values: list[float]) -> str:
    return EZ._mm(values)


def _hcell(x: dict | None) -> str:
    return EZ._hcell(x)


def _states(c: Counter) -> str:
    return ", ".join(f"{k} {c.get(k, 0)}" for k in H_STATES if c.get(k, 0)) or "none"


def _yn(v) -> str:
    return "-" if v is None else ("yes" if v else "no")


def render(recs: list[dict], env: str, since: date, until: date, head: str, now: datetime,
           last_bar: date | None, issues: dict, steps: list, bar_tickers: set,
           held_seed_n: int | None = None) -> str:
    s = summary(recs)
    nf, ms = issues["nonfinite"], issues["missing"]
    hz_txt = ", ".join(map(str, HORIZONS))
    lines = [f"# Plan breakout-entry readout R-T2 ({env}, plans {since} to {until})", "",
             f"Generated {now.strftime('%Y-%m-%d %H:%M UTC')} at code {head}. {NOTE} "
             "Breakout: an in-force full session's daily close at or above the plan's compiled "
             "add_trigger (agents/plans.py compile_plan: a close above t1's resistance band). "
             "(a) verdict entry = the first regular-session close at or after the plan's "
             "creation; (b) breakout entry = the breakout session's close. Forward returns over "
             f"{hz_txt} {BENCH} sessions as raw % / excess over {BENCH} in points (price_history "
             f"daily bars, latest {last_bar or '-'}). Percent, counts, ids, dates and labels "
             f"only. n < {MIN_N} = insufficient.", "",
             "## Bar checks (before any result)", "",
             f"Non-finite bars (NaN or infinite high/low/close, not dropped): {len(nf)}"
             + (f"; tickers: {', '.join(sorted({t for t, _ in nf}))} "
                f"({', '.join(f'{t} {d}' for t, d in nf)})" if nf else "") + ".",
             f"Bars with a missing high/low/close (not dropped): {len(ms)}"
             + (f"; tickers: {', '.join(sorted({t for t, _ in ms}))}" if ms else "") + "."]
    named = [t for t in EZ.SPLIT_NAMES if t in bar_tickers]
    step_txt = ", ".join(f"{t} {d} x{r}" for t, d, r in steps) or "none"
    lines.append(f"Caveat, split steps (close-to-close outside x{EZ.SPLIT_LO} to x{EZ.SPLIT_HI}, "
                 f"flag only, nothing adjusted): {step_txt}."
                 + (f" {', '.join(named)} in the bars: add_trigger and structural_stop are "
                    "compiled at the time; the bars may be split-adjusted." if named else ""))
    lines += ["", "## Summary", "",
              f"Plans read: {s['plans']} (held_seed plans excluded before this: "
              f"{'-' if held_seed_n is None else held_seed_n}). Held at creation, excluded: "
              f"{s['held']}. Held basis: creator flag {s['basis'].get('creator flag', 0)}, open "
              f"lots {s['basis'].get('open lots', 0)}; creator flag disagrees with open lots: "
              f"{s['disagree']}.",
              f"Not held at creation: {s['scored']}. With a usable add_trigger: {s['usable']} on "
              f"{len({r['ticker'] for r in recs if not r['held'] and r['trigger_reason'] is None})}"
              " names. Without one (counted, not scored): "
              + ", ".join(f"{k} {s['reasons'].get(k, 0)}" for k in TRIGGER_REASONS) + ".",
              f"add_trigger % above entry: {PF.describe(s['trigger_pct'])}.",
              "Breakout states: " + ", ".join(f"{k} {s['bo_states'].get(k, 0)}"
                                              for k in BO_STATES) + ".",
              f"Broke out while in force: {EZ._share(s['broke'], s['usable'])}. Sessions to the "
              f"breakout (0 = first full session), median: {EZ._med(s['sessions'])}. Verdict "
              f"session's own close already at or above add_trigger (informational): "
              f"{s['verdict_above']}.",
              f"structural_stop touched (daily low) strictly before the breakout: "
              f"{EZ._share(s['stop_before'], s['broke'])} of plans that broke out; first touch on "
              f"the breakout session: {s['stop_same']}. Stop touched ever while in force, all "
              "usable plans: " + ", ".join(f"{k} {s['stop_states'].get(k, 0)}"
                                           for k in STOP_STATES)
              + f"; of plans without a breakout: {s['stop_no_bo']} of {s['no_bo']}.",
              f"Plans with an actual BUY in force: {s['bought']} (vs the breakout: "
              + (", ".join(f"{k} {v}" for k, v in sorted(s["buy_vs"].items())) or "none") + ").",
              "", "### Forward excess by entry", "",
              "| horizon | (a) verdict: excess | (a) raw | (a) not ok | (b) breakout: excess | "
              "(b) raw | (b) not ok | actual BUY: excess | actual not ok |",
              "|---:|---|---|---|---|---|---|---|---|"]
    no = lambda c: _states(Counter({k: v for k, v in c.items() if k != "ok"}))  # noqa: E731
    for hz in HORIZONS:
        x = s["h"][hz]
        lines.append(f"| {hz} | {_mm(x['a_ex'])} | {_mm(x['a_raw'])} | {no(x['a_states'])} | "
                     f"{_mm(x['b_ex'])} | {_mm(x['b_raw'])} | {no(x['b_states'])} | "
                     f"{_mm(x['act_ex'])} | {no(x['act_states'])} |")
    lines += ["", "### Paired, plans that broke out (b excess - a excess, points)", "",
              "| horizon | same length (each leg h sessions from its own base) | same end date "
              "(a held to b's h-th session) | (a) same-end not ok |",
              "|---:|---|---|---|"]
    for hz in HORIZONS:
        x = s["h"][hz]
        lines.append(f"| {hz} | {_mm(x['same_len'])} | {_mm(x['same_end'])} | "
                     f"{no(x['am_states'])} |")
    lines += ["",
              "Pending (horizon not yet complete): (a) " + ", ".join(
                  f"{hz}s {s['h'][hz]['a_states'].get('pending', 0)}" for hz in HORIZONS)
              + "; (b) " + ", ".join(
                  f"{hz}s {s['h'][hz]['b_states'].get('pending', 0)}" for hz in HORIZONS)
              + "; (a) same-end " + ", ".join(
                  f"{hz}s {s['h'][hz]['am_states'].get('pending', 0)}" for hz in HORIZONS)
              + "; plans not broken out yet "
              f"{s['bo_states'].get('not broken out yet', 0) + s['bo_states'].get('no sessions yet', 0)}.",
              "Same length compares equal holding periods over different market days; same end "
              "date compares the same exit day, with (a) holding longer. Plans of one name "
              "overlap, so values are not independent samples.", "",
              "## Per plan with a usable add_trigger", "",
              "| plan | name | status | created (ET) | trigger % above entry | verdict session | "
              "breakout | breakout date | session # | stop | stop session # | stop before "
              "breakout | a 5 | a 10 | a 20 | b 5 | b 10 | b 20 | BUY trade | BUY vs breakout |",
              "|---:|---|---|---|---:|---|---|---|---:|---|---:|---|---|---|---|---|---|---|---:|---|"]
    usable = sorted((r for r in recs if not r["held"] and r["trigger_reason"] is None),
                    key=lambda r: (r["ticker"], r["created"], r["plan_id"]))
    for r in usable:
        lines.append(
            f"| {r['plan_id']} | {r['ticker']} | {r['status']} | {r['created']} | "
            f"{r['trigger_pct']:+.2f} | {r['verdict_session'] or 'pending'} | {r['bo_state']} | "
            f"{r['bo_date'] or '-'} | {'-' if r['bo_session'] is None else r['bo_session']} | "
            f"{r['stop_state']} | {'-' if r['stop_session'] is None else r['stop_session']} | "
            f"{_yn(r['stop_before'])} | "
            + " | ".join(_hcell(r["a"].get(hz)) for hz in HORIZONS) + " | "
            + " | ".join(_hcell(r["b"].get(hz)) for hz in HORIZONS)
            + f" | {r['buy_id'] if r['buy_id'] is not None else '-'} | "
            f"{r['buy_vs_breakout'] or '-'} |")
    lines += ["", "Cells: raw % / excess over SPY in points, or the horizon state.", "",
              "## Plans without a usable add_trigger (counted, not scored)", "",
              "| plan | name | status | created (ET) | levels_source | reason |",
              "|---:|---|---|---|---|---|"]
    for r in sorted((r for r in recs if not r["held"] and r["trigger_reason"] is not None),
                    key=lambda r: (r["ticker"], r["created"], r["plan_id"])):
        lines.append(f"| {r['plan_id']} | {r['ticker']} | {r['status']} | {r['created']} | "
                     f"{r['levels_source'] or 'NULL'} | {r['trigger_reason']} |")
    return "\n".join(lines).rstrip() + "\n"


# ---- fetch --------------------------------------------------------------

_PLANS_SQL = """
SELECT id, ticker, status, source, created_at, closed_at, entry_price, horizon_end,
       structural_stop, add_trigger, levels_source
FROM trade_plans
WHERE created_at >= %(start)s AND created_at < %(end)s
  AND (trading_env = %(env)s OR trading_env IS NULL)
"""
_PLAN_FIELDS = ("id", "ticker", "status", "source", "created_at", "closed_at", "entry_price",
                "horizon_end", "structural_stop", "add_trigger", "levels_source")


def main(argv=None, now: datetime | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default=DEFAULT_SINCE, help="YYYY-MM-DD, New York date")
    ap.add_argument("--until", help="YYYY-MM-DD, New York date, exclusive; default tomorrow")
    ap.add_argument("--env", default="live")
    ap.add_argument("--out", help="write the markdown here instead of stdout")
    ap.add_argument("--json", help="also write the records (no prices) here")
    args = ap.parse_args(argv)
    now = now or datetime.now(timezone.utc)
    if os.getenv("SUPABASE_PORT", "") != REQUIRED_PORT:
        print(f"SUPABASE_PORT must be {REQUIRED_PORT} (the transaction pooler); not reading.",
              file=sys.stderr)
        return 2
    if EZ.in_quiet_window(now):
        print("04:50-05:12 ET is the stack's start; not reading.", file=sys.stderr)
        return 2
    try:
        since = date.fromisoformat(args.since)
        until = (date.fromisoformat(args.until) if args.until
                 else now.astimezone(NY).date() + timedelta(days=1))
    except ValueError:
        print("--since / --until must be YYYY-MM-DD.", file=sys.stderr)
        return 2
    if until <= since:
        print("--until must be after --since.", file=sys.stderr)
        return 2
    start = datetime.combine(since, time(0), tzinfo=NY)
    end = datetime.combine(until, time(0), tzinfo=NY)

    sys.path.insert(0, EZ.db_root())
    import db
    if not os.getenv("SUPABASE_HOST"):
        print(f"No SUPABASE_HOST after importing {getattr(db, '__file__', 'db')} (no .env beside "
              "it?); run with env -C ~/Desktop/trading_bot. Not connecting.", file=sys.stderr)
        return 2
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = %s", (STATEMENT_TIMEOUT_MS,))
            cur.execute(_PLANS_SQL, {"start": start, "end": end, "env": args.env})
            plans = [dict(zip(_PLAN_FIELDS, row)) for row in cur.fetchall()]
            for p in plans:
                for k in ("entry_price", "structural_stop", "add_trigger"):
                    p[k] = PF._num(p[k])
            tickers = sorted({p["ticker"] for p in plans})
            cur.execute("SELECT ticker, date, high, low, close FROM price_history "
                        "WHERE ticker = ANY(%s) AND date >= %s ORDER BY ticker, date",
                        (tickers + [BENCH], since - timedelta(days=7)))
            bars: dict = {}
            for t, d, h, l, c in cur.fetchall():
                bars.setdefault(t, []).append({"date": d, "high": PF._num(h), "low": PF._num(l),
                                               "close": PF._num(c)})
            cur.execute(EZ._CREATORS_SQL, {"tickers": tickers, "vstart": start - timedelta(days=1),
                                           "rels": list(EZ.CREATOR_RELATIONS)})
            creators = EZ.creator_flags(EZ.build_creators(cur.fetchall()))
            cur.execute(EZ._LOTS_SQL, {"tickers": tickers, "env": args.env, "end": end})
            lots = [{"ticker": t, "entry_date": e, "exit_at": x, "orphaned_at": o}
                    for t, e, x, o in cur.fetchall()]
            cur.execute(EZ._BUYS_SQL, {"tickers": tickers, "env": args.env, "start": start})
            buys = [{"trade_id": i, "ticker": t, "timestamp": ts, "price": PF._num(px),
                     "price_source": src} for i, t, ts, px, src in cur.fetchall()]
    finally:
        try:
            conn.rollback()
        finally:
            db._put_conn(conn)
    issues = EZ.bar_issues(bars)
    steps = EZ.split_step_flags(bars)
    recs = analyse(plans, bars, creators, lots, buys)
    last_bar = max((b["date"] for bs in bars.values() for b in bs), default=None)
    try:
        head = subprocess.run(["git", "-C", HERE, "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
    except Exception:
        head = ""
    text = render(recs, args.env, since, until, head or "unknown", now, last_bar, issues, steps,
                  set(bars), sum(p.get("source") == "held_seed" for p in plans))
    if args.json:
        with open(args.json, "w") as f:
            json.dump({"generated": now.isoformat(), "code_version": head or "unknown",
                       "env": args.env, "since": since.isoformat(), "until": until.isoformat(),
                       "note": NOTE, "bar_issues": issues, "split_steps": steps,
                       "plans": recs}, f, indent=1, default=str)
    if args.out:
        with open(args.out, "w") as f:
            f.write(text)
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
