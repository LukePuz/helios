"""Plan entry-zone readout (R48): for analyst plans written while the name
was not held, did the price later enter the plan's entry zone while the
plan was in force, and how did a zone entry's forward return compare with
the bot's actual entry?

Engineering diagnostic (pilot phase), not a study result. It asks whether
waiting for the zone would have beaten entering at the market when the
news came; it applies no rule and no threshold, and what any of it means
for the entry logic is Luke's. Percent, counts, ids, dates and labels
only: no price, dollar figure or share count is printed.

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \
        scripts/plan_entry_zone_readout.py [--since 2026-10-28] \
        [--until 2026-12-06] [--env live] [--out FILE] [--json FILE]

Definitions:
  - Plans: trade_plans rows created in [--since, --until) (New York dates;
    default since 2026-10-28, until tomorrow) in --env or with a NULL env.
    held_seed plans are excluded (a held_seed plan is written for a held
    position by definition).
  - Not held at creation: the creating verdict's own flag,
    provenance.plan.held, on the signals row whose provenance.plan names
    the plan (plan_id on a NEW_PLAN, new_plan_id on a REVISE; earliest
    first). plans.observe sets it from db.get_position_stop at the moment
    the plan was written ("has a position_stops row"). When no creating
    verdict is read, or its flag is missing, the fallback is trade_outcomes
    open lots at created_at: a row on the ticker in --env with entry_date
    at or before created_at, no exit (COALESCE(exit_fill_at, exit_date))
    at or before created_at and no orphaned_at at or before created_at;
    none = not held. The basis is counted, and the lots check is also run
    on every plan with a creator flag, so disagreements are counted. Plans
    held at creation are excluded and counted.
  - Entry zone (agents/plans.py plan_says: price <= entry * 1.05 gives BUY
    "within 5% of the plan entry"): a session's daily low at or below
    entry_price x 1.05. entry_price is the verdict's brief price when the
    plan was written, so the zone includes the creation price: a plan
    misses the zone only when the price stays more than 5% above it.
  - In-force sessions (plan_breach_followup_readout._in_force_sessions,
    imported by path, itself on plan_forward_readout's window): the cached
    daily bars (price_history) of the full sessions from the first 09:30
    ET open at or after created_at through horizon_end, dated on or before
    closed_at's New York date (any session while the plan is still open).
    The zone touch is the first in-force session whose low is in the zone;
    its number is 0-based (0 = first full session). A low that is missing,
    NaN or infinite at or before the touch (any in-force session when none
    touched) makes the plan "non-finite": not scored, counted and named.
    Zone states: entered; not entered (the plan closed, or its horizon
    ended on the cached bars); not entered yet (still open); no sessions
    yet (open, no full session cached since creation); no in-force session
    (closed or past its horizon before a full session, such as a plan
    superseded on its creation day); entry missing; non-finite.
  - Days to the zone: the touch's session number, and calendar days from
    created_at's New York date to the touch date.
  - Zone close % from entry: (touch session's close / entry_price - 1) x
    100.
  - Session calendar: SPY's cached daily bars. A horizon of h sessions
    from a base session ends at the h-th SPY session after it.
  - Zone forward return at h = 5, 10, 20: (close at the end session /
    touch session's close - 1) x 100; SPY's over the same sessions the
    same way; excess = raw - SPY, in percentage points. The window runs
    past closed_at (the question is what followed the touch).
  - Actual entry: the earliest trades row with side BUY on the ticker in
    --env whose timestamp is at or after created_at, before closed_at
    (while the plan is open, any time) and on or before horizon_end's New
    York date, with a finite positive price (trades.price, the broker fill
    where price_source is 'fill'; the source is shown). Its base session
    is the SPY session on the fill's New York date, else the last one
    before it (a fill dated after the latest cached SPY session is
    pending). Actual forward return at h: (close at the h-th session
    after the base session / trades.price - 1) x 100; SPY from the base
    session's close to the same end close. The stock's leg from the fill
    to the base session's close has no SPY match (daily bars only).
  - Horizon states: ok; pending (the SPY calendar has fewer than h
    sessions after the base yet); bar missing (SPY has the end or base
    session but the ticker has no bar on it); non-finite (a missing, NaN or
    infinite close at the base or end). Only ok values are summarised.
  - Summary: mean and median excess per horizon for zone entries and for
    actual entries, and, for plans with both, the paired difference zone
    excess - actual excess. n < 5 is marked insufficient. The zone and
    actual windows start on different sessions, so they cover different
    market days.

Plans of one ticker overlap (revisions share bars and fills), so they are
not independent; the per-plan table names them. Non-finite and missing
bar values are counted and named first and never dropped. A close-to-close
step outside x0.6 to x1.67 is flagged as a possible split step (flag only,
nothing adjusted); SNDK, MNST and APH are named on the caveat line
whenever they are in the bars. SUPABASE_PORT must be 6543 (the transaction
pooler); one read-only transaction with a statement timeout, rolled back.
It does not read between 04:50 and 05:12 ET (the stack's start). db is
imported from the working directory when it holds a db.py (the live clone,
with its .env), else from beside this script; with no SUPABASE_HOST after
the import the readout stops before connecting. Imports: db,
scripts/plan_breach_followup_readout.py (and through it
scripts/plan_forward_readout.py) and the standard library.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import statistics
import subprocess
import sys
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REQUIRED_PORT = "6543"
STATEMENT_TIMEOUT_MS = 60000
NY = ZoneInfo("America/New_York")
QUIET_START, QUIET_END = time(4, 50), time(5, 12)
DEFAULT_SINCE = "2026-10-28"
MIN_N = 5
ZONE_MULT = 1.05            # agents/plans.py plan_says: price <= entry * 1.05
HORIZONS = (5, 10, 20)
BENCH = "SPY"
SPLIT_NAMES = ("SNDK", "MNST", "APH")
SPLIT_LO, SPLIT_HI = 0.6, 1.67   # flag-only display band for a close-to-close step
ZONE_STATES = ("entered", "not entered", "not entered yet", "no sessions yet",
               "no in-force session", "entry missing", "non-finite")
H_STATES = ("ok", "pending", "bar missing", "non-finite")
CREATOR_RELATIONS = ("NEW_PLAN", "REVISE", "SEEDED")
NOTE = ("Engineering diagnostic, not a study result. Record-only: no rule or threshold is "
        "applied; whether waiting for the entry zone should change entries is Luke's.")


def _load_breach():
    """scripts/plan_breach_followup_readout.py as a module, by path (no
    sys.path change wins over db_root: main inserts that after this load)."""
    spec = importlib.util.spec_from_file_location(
        "plan_breach_followup_readout", os.path.join(HERE, "plan_breach_followup_readout.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


PB = _load_breach()
PF = PB.PF
_fnum = PB._fnum


def db_root(cwd: str | None = None) -> str:
    """The directory db is imported from: cwd when it holds a db.py, else
    this script's checkout."""
    cwd = os.getcwd() if cwd is None else cwd
    return cwd if os.path.isfile(os.path.join(cwd, "db.py")) else ROOT


def in_quiet_window(now: datetime) -> bool:
    t = now.astimezone(NY).time()
    return QUIET_START <= t < QUIET_END


def _ny_date(t) -> date | None:
    t = PF._aware(t)
    return t.astimezone(NY).date() if t else None


# ---- bar QA -------------------------------------------------------------

def bar_issues(bars: dict) -> dict:
    """{"nonfinite": [(ticker, date)], "missing": [(ticker, date)]}: bars
    with a NaN or infinite high/low/close (scripts/_bar_qa.py's rule), and
    bars with a missing (None) one. Nothing is dropped. Pure."""
    nonfinite = PF._bar_qa().nonfinite_bars(bars)
    missing = sorted((str(t), str(b["date"])[:10]) for t, bs in bars.items() for b in bs
                     if any(b.get(k) is None for k in ("high", "low", "close")))
    return {"nonfinite": nonfinite, "missing": missing}


def split_step_flags(bars: dict) -> list[tuple[str, str, float]]:
    """(ticker, date, ratio) for each close-to-close step outside
    [SPLIT_LO, SPLIT_HI] between consecutive cached bars. Flag only. Pure."""
    out = []
    for t, bs in bars.items():
        prev = None
        for b in sorted(bs, key=lambda b: b["date"]):
            c = _fnum(b.get("close"))
            if c is not None and c > 0:
                if prev is not None:
                    r = c / prev
                    if r < SPLIT_LO or r > SPLIT_HI:
                        out.append((str(t), str(b["date"])[:10], round(r, 2)))
                prev = c
    return sorted(out)


# ---- held at creation ---------------------------------------------------

def creator_flags(verdicts: list[dict]) -> dict:
    """{plan id: (signal id, held flag or None)} from the earliest verdict
    that wrote each plan (plan_id on NEW_PLAN / SEEDED, new_plan_id on
    REVISE). Pure."""
    out: dict = {}
    for v in sorted(verdicts, key=lambda v: (PF._aware(v["timestamp"]), v["signal_id"])):
        rel = v.get("relation")
        pid = v.get("new_plan_id") if rel == "REVISE" else (
            v.get("plan_id") if rel in ("NEW_PLAN", "SEEDED") else None)
        if pid is not None and pid not in out:
            out[pid] = (v["signal_id"], v.get("held"))
    return out


def open_lot_at(lots: list[dict], ticker: str, at) -> bool:
    """True when a trade_outcomes lot on ticker was open at `at` (module
    docstring). Pure."""
    at = PF._aware(at)
    for lot in lots:
        if lot["ticker"] != ticker:
            continue
        entry = PF._aware(lot.get("entry_date"))
        if entry is None or entry > at:
            continue
        ex, orph = PF._aware(lot.get("exit_at")), PF._aware(lot.get("orphaned_at"))
        if (ex is None or ex > at) and (orph is None or orph > at):
            return True
    return False


def held_at_creation(plan: dict, creators: dict, lots: list[dict]) -> dict:
    """{"held", "basis", "creator_id", "lots_held"}: held from the creator
    verdict's flag, else from open lots. Pure."""
    lots_held = open_lot_at(lots, plan["ticker"], plan["created_at"])
    sid, flag = creators.get(plan["id"], (None, None))
    if isinstance(flag, bool):
        return {"held": flag, "basis": "creator flag", "creator_id": sid, "lots_held": lots_held}
    return {"held": lots_held, "basis": "open lots", "creator_id": sid, "lots_held": lots_held}


# ---- zone ---------------------------------------------------------------

def find_zone_entry(plan: dict, bars: list[dict], last_bar: date | None) -> dict:
    """{"state", "date", "index"}: the first in-force full session whose
    low is at or below entry_price x ZONE_MULT (module docstring). Pure."""
    none = {"date": None, "index": None}
    entry = plan.get("entry_price")
    if entry is not None and not PF._finite(entry):
        return {"state": "non-finite", **none}
    entry = _fnum(entry)
    if entry is None or entry <= 0:
        return {"state": "entry missing", **none}
    end = PF._day(plan.get("horizon_end"))
    over = plan.get("closed_at") is not None or (
        end is not None and last_bar is not None and last_bar >= end)
    in_force = PB._in_force_sessions(plan, bars)
    if not in_force:
        return {"state": "no in-force session" if over else "no sessions yet", **none}
    zone = entry * ZONE_MULT
    for i, b in enumerate(in_force):
        low = _fnum(b.get("low"))
        if low is None:
            return {"state": "non-finite", **none}
        if low <= zone:
            return {"state": "entered", "date": b["date"], "index": i}
    return {"state": "not entered" if over else "not entered yet", **none}


def zone_forward_return(base_price, base_date: date, closes: dict, cal: list[date],
                        bench: dict, h: int) -> dict:
    """{"state", "raw", "spy", "excess"} in % / points, 2 places, for h
    sessions after base_date on the SPY calendar `cal`; base_price is the
    stock's base (a close or a fill), and SPY's base is its close on
    base_date. closes and bench map date -> close (None allowed). Pure."""
    out = {"state": None, "raw": None, "spy": None, "excess": None}
    if base_date not in cal:
        out["state"] = "bar missing"
        return out
    i = cal.index(base_date)
    if i + h >= len(cal):
        out["state"] = "pending"
        return out
    end_d = cal[i + h]
    if end_d not in closes:
        out["state"] = "bar missing"
        return out
    vals = (_fnum(base_price), _fnum(closes[end_d]), _fnum(bench.get(base_date)),
            _fnum(bench.get(end_d)))
    if any(v is None or v <= 0 for v in vals):
        out["state"] = "non-finite"
        return out
    b, e, sb, se = vals
    raw, spy = (e / b - 1) * 100, (se / sb - 1) * 100
    out.update(state="ok", raw=round(raw, 2), spy=round(spy, 2), excess=round(raw - spy, 2))
    return out


def fill_session(ts, cal: list[date]) -> date | None:
    """The SPY session on the fill's New York date, else the last before
    it; None when none is on or before it, or the fill is after the last
    cached session (its own session's bar is not in yet: pending). Pure."""
    d = _ny_date(ts)
    if not cal or d > cal[-1]:
        return None
    prior = [c for c in cal if c <= d]
    return prior[-1] if prior else None


def actual_entry(plan: dict, buys: list[dict]) -> dict | None:
    """The earliest BUY on the plan's ticker inside its in-force life
    (module docstring), or None. Pure."""
    c = PF._aware(plan["created_at"])
    closed = PF._aware(plan.get("closed_at"))
    end = PF._day(plan.get("horizon_end"))
    xs = [b for b in buys if b["ticker"] == plan["ticker"]
          and PF._aware(b["timestamp"]) >= c
          and (closed is None or PF._aware(b["timestamp"]) < closed)
          and (end is None or _ny_date(b["timestamp"]) <= end)
          and _fnum(b.get("price")) is not None and _fnum(b["price"]) > 0]
    xs.sort(key=lambda b: (PF._aware(b["timestamp"]), b["trade_id"]))
    return xs[0] if xs else None


def _closes(bars: list[dict]) -> dict:
    return {b["date"]: b.get("close") for b in bars}


def analyse(plans: list[dict], bars: dict, creators: dict, lots: list[dict],
            buys: list[dict]) -> list[dict]:
    """One record per non-held_seed plan: held basis and, when not held at
    creation, the zone state, its forward returns and the actual entry's.
    Records carry no price. Pure."""
    cal = sorted(b["date"] for b in bars.get(BENCH, []))
    bench = _closes(bars.get(BENCH, []))
    last_bar = max((b["date"] for bs in bars.values() for b in bs), default=None)
    out = []
    for p in plans:
        if p.get("source") == "held_seed":
            continue
        tb = bars.get(p["ticker"], [])
        closes = _closes(tb)
        h = held_at_creation(p, creators, lots)
        rec = {"plan_id": p["id"], "ticker": p["ticker"], "source": p.get("source"),
               "status": p.get("status"),
               "created": PF._aware(p["created_at"]).astimezone(NY).strftime("%Y-%m-%d %H:%M"),
               "held": h["held"], "held_basis": h["basis"], "creator_id": h["creator_id"],
               "lots_held": h["lots_held"], "state": None, "zone_date": None,
               "zone_session": None, "zone_days": None, "zone_close_pct": None,
               "zone": {}, "buy_id": None, "buy_date": None, "buy_source": None,
               "buy_session": None, "actual": {}}
        if h["held"]:
            out.append(rec)
            continue
        z = find_zone_entry(p, tb, last_bar)
        rec.update(state=z["state"], zone_session=z["index"])
        if z["state"] == "entered":
            d = z["date"]
            rec["zone_date"] = d.isoformat()
            rec["zone_days"] = (d - _ny_date(p["created_at"])).days
            entry, zc = _fnum(p.get("entry_price")), _fnum(closes.get(d))
            rec["zone_close_pct"] = (round((zc / entry - 1) * 100, 2)
                                     if zc is not None and zc > 0 else None)
            rec["zone"] = {hz: zone_forward_return(closes.get(d), d, closes, cal, bench, hz)
                           for hz in HORIZONS}
        buy = actual_entry(p, buys)
        if buy is not None:
            base = fill_session(buy["timestamp"], cal)
            rec.update(buy_id=buy["trade_id"], buy_date=_ny_date(buy["timestamp"]).isoformat(),
                       buy_source=buy.get("price_source") or "none",
                       buy_session=base.isoformat() if base else None)
            rec["actual"] = {hz: (zone_forward_return(buy["price"], base, closes, cal, bench, hz)
                                  if base is not None else
                                  {"state": "pending", "raw": None, "spy": None, "excess": None})
                             for hz in HORIZONS}
        out.append(rec)
    return out


# ---- summary and render -------------------------------------------------

def _mm(values: list[float]) -> str:
    n = len(values)
    if n < MIN_N:
        return f"insufficient (n={n})"
    return (f"mean {statistics.fmean(values):+.2f}, median {statistics.median(values):+.2f} "
            f"(n={n})")


def summary(recs: list[dict]) -> dict:
    """Counts and per-horizon value lists. Pure."""
    scored = [r for r in recs if not r["held"]]
    entered = [r for r in scored if r["state"] == "entered"]
    bought = [r for r in scored if r["buy_id"] is not None]
    s = {"plans": len(recs), "held": sum(bool(r["held"]) for r in recs),
         "basis": Counter(r["held_basis"] for r in recs),
         "disagree": sum(r["held_basis"] == "creator flag" and r["held"] != r["lots_held"]
                         for r in recs),
         "scored": len(scored), "states": Counter(r["state"] for r in scored),
         "entered": len(entered), "bought": len(bought),
         "both": sum(r["buy_id"] is not None for r in entered),
         "sessions": [float(r["zone_session"]) for r in entered],
         "days": [float(r["zone_days"]) for r in entered if r["zone_days"] is not None],
         "close_pct": [r["zone_close_pct"] for r in entered if r["zone_close_pct"] is not None],
         "h": {}}
    for hz in HORIZONS:
        zs = [r["zone"][hz] for r in entered]
        acts = [r["actual"][hz] for r in bought]
        paired = [r["zone"][hz]["excess"] - r["actual"][hz]["excess"] for r in entered
                  if r["buy_id"] is not None and r["zone"][hz]["state"] == "ok"
                  and r["actual"][hz]["state"] == "ok"]
        s["h"][hz] = {
            "zone_ex": [x["excess"] for x in zs if x["state"] == "ok"],
            "zone_raw": [x["raw"] for x in zs if x["state"] == "ok"],
            "zone_states": Counter(x["state"] for x in zs),
            "act_ex": [x["excess"] for x in acts if x["state"] == "ok"],
            "act_raw": [x["raw"] for x in acts if x["state"] == "ok"],
            "act_states": Counter(x["state"] for x in acts),
            "paired": [round(v, 2) for v in paired]}
    return s


def _share(k: int, n: int) -> str:
    if n < MIN_N:
        return f"{k} of {n} (insufficient)"
    return f"{k} of {n} ({k / n:.0%})"


def _med(values: list[float]) -> str:
    n = len(values)
    return f"insufficient (n={n})" if n < MIN_N else f"{statistics.median(values):g} (n={n})"


def _p(v) -> str:
    return "-" if v is None else f"{v:+.2f}"


def _hcell(x: dict | None) -> str:
    if not x:
        return "-"
    if x["state"] != "ok":
        return x["state"]
    return f"{x['raw']:+.2f} / {x['excess']:+.2f}"


def _states(c: Counter) -> str:
    return ", ".join(f"{k} {c.get(k, 0)}" for k in H_STATES if c.get(k, 0)) or "none"


def render(recs: list[dict], env: str, since: date, until: date, head: str, now: datetime,
           last_bar: date | None, issues: dict, steps: list, bar_tickers: set,
           held_seed_n: int | None = None) -> str:
    s = summary(recs)
    nf, ms = issues["nonfinite"], issues["missing"]
    lines = [f"# Plan entry-zone readout R48 ({env}, plans {since} to {until})", "",
             f"Generated {now.strftime('%Y-%m-%d %H:%M UTC')} at code {head}. {NOTE} "
             f"Entry zone: daily low at or below the plan entry x {ZONE_MULT} (agents/plans.py "
             f"plan_says) on in-force full sessions after creation (price_history daily bars, "
             f"latest {last_bar or '-'}). Forward returns over {', '.join(map(str, HORIZONS))} "
             f"{BENCH} sessions as raw % / excess over {BENCH} in points. Percent, counts, ids, "
             f"dates and labels only. n < {MIN_N} = insufficient.", "",
             "## Bar checks (before any result)", "",
             f"Non-finite bars (NaN or infinite high/low/close, not dropped): {len(nf)}"
             + (f"; tickers: {', '.join(sorted({t for t, _ in nf}))} "
                f"({', '.join(f'{t} {d}' for t, d in nf)})" if nf else "") + ".",
             f"Bars with a missing high/low/close (not dropped): {len(ms)}"
             + (f"; tickers: {', '.join(sorted({t for t, _ in ms}))}" if ms else "") + "."]
    named = [t for t in SPLIT_NAMES if t in bar_tickers]
    step_txt = ", ".join(f"{t} {d} x{r}" for t, d, r in steps) or "none"
    lines.append(f"Caveat, split steps (close-to-close outside x{SPLIT_LO} to x{SPLIT_HI}, flag "
                 f"only, nothing adjusted): {step_txt}."
                 + (f" {', '.join(named)} in the bars: check their split steps against the plan "
                    "entries (entry_price is the price at the time; the bars may be "
                    "split-adjusted)." if named else ""))
    lines += ["", "## Summary", "",
              f"Plans read: {s['plans']} (held_seed plans excluded before this: "
              f"{'-' if held_seed_n is None else held_seed_n}). Held at creation, excluded: "
              f"{s['held']}. Held basis: creator flag {s['basis'].get('creator flag', 0)}, open "
              f"lots {s['basis'].get('open lots', 0)}; creator flag disagrees with open lots: "
              f"{s['disagree']}.",
              f"Not held at creation (scored): {s['scored']} on "
              f"{len({r['ticker'] for r in recs if not r['held']})} names. Zone states: "
              + ", ".join(f"{k} {s['states'].get(k, 0)}" for k in ZONE_STATES) + ".",
              f"Entered the zone in force: {_share(s['entered'], s['scored'])}. Sessions to the "
              f"zone (0 = first full session), median: {_med(s['sessions'])}; calendar days, "
              f"median: {_med(s['days'])}.",
              f"Zone close % from entry: {PF.describe(s['close_pct'])}.",
              f"Plans with an actual BUY in force: {s['bought']}; with both a zone entry and a "
              f"BUY: {s['both']}.", "",
              "| horizon | zone entries: excess | zone: raw | zone not ok | actual entries: "
              "excess | actual: raw | actual not ok | paired zone - actual excess |",
              "|---:|---|---|---|---|---|---|---|"]
    for hz in HORIZONS:
        x = s["h"][hz]
        zno = Counter({k: v for k, v in x["zone_states"].items() if k != "ok"})
        ano = Counter({k: v for k, v in x["act_states"].items() if k != "ok"})
        lines.append(f"| {hz} | {_mm(x['zone_ex'])} | {_mm(x['zone_raw'])} | {_states(zno)} | "
                     f"{_mm(x['act_ex'])} | {_mm(x['act_raw'])} | {_states(ano)} | "
                     f"{_mm(x['paired'])} |")
    pend_z = {hz: s["h"][hz]["zone_states"].get("pending", 0) for hz in HORIZONS}
    pend_a = {hz: s["h"][hz]["act_states"].get("pending", 0) for hz in HORIZONS}
    lines += ["",
              "Pending (horizon not yet complete): zone " + ", ".join(
                  f"{hz}s {pend_z[hz]}" for hz in HORIZONS) + "; actual " + ", ".join(
                  f"{hz}s {pend_a[hz]}" for hz in HORIZONS) + ".",
              "Zone and actual windows start on different sessions and plans of one name "
              "overlap, so the columns are not independent samples.", "",
              "## Per plan (not held at creation)", "",
              "| plan | name | status | created (ET) | held basis | zone | zone date | session # | "
              "days | zone close % from entry | zone 5 | zone 10 | zone 20 | BUY trade | BUY date "
              "| price source | actual 5 | actual 10 | actual 20 |",
              "|---:|---|---|---|---|---|---|---:|---:|---:|---|---|---|---:|---|---|---|---|---|"]
    for r in sorted((r for r in recs if not r["held"]),
                    key=lambda r: (r["ticker"], r["created"], r["plan_id"])):
        z, a = r["zone"], r["actual"]
        lines.append(
            f"| {r['plan_id']} | {r['ticker']} | {r['status']} | {r['created']} | "
            f"{r['held_basis']} | {r['state']} | {r['zone_date'] or '-'} | "
            f"{'-' if r['zone_session'] is None else r['zone_session']} | "
            f"{'-' if r['zone_days'] is None else r['zone_days']} | {_p(r['zone_close_pct'])} | "
            + " | ".join(_hcell(z.get(hz)) for hz in HORIZONS)
            + f" | {r['buy_id'] if r['buy_id'] is not None else '-'} | {r['buy_date'] or '-'} | "
            f"{r['buy_source'] or '-'} | " + " | ".join(_hcell(a.get(hz)) for hz in HORIZONS)
            + " |")
    lines += ["", "Cells: raw % / excess over SPY in points, or the horizon state."]
    return "\n".join(lines).rstrip() + "\n"


# ---- fetch --------------------------------------------------------------

_PLANS_SQL = """
SELECT id, ticker, status, source, created_at, closed_at, entry_price, horizon_end
FROM trade_plans
WHERE created_at >= %(start)s AND created_at < %(end)s
  AND (trading_env = %(env)s OR trading_env IS NULL)
"""

_CREATORS_SQL = """
SELECT s.id, s.timestamp, s.provenance->'plan'->>'relation',
       s.provenance->'plan'->>'new_plan_id', s.provenance->'plan'->>'plan_id',
       s.provenance->'plan'->>'held'
FROM signals s
WHERE s.symbol = ANY(%(tickers)s) AND s.timestamp >= %(vstart)s
  AND s.provenance->'plan'->>'relation' = ANY(%(rels)s)
"""

_LOTS_SQL = """
SELECT ticker, entry_date, COALESCE(exit_fill_at, exit_date), orphaned_at
FROM trade_outcomes
WHERE ticker = ANY(%(tickers)s) AND trading_env = %(env)s AND entry_date < %(end)s
"""

_BUYS_SQL = """
SELECT id, symbol, timestamp, price, price_source
FROM trades
WHERE symbol = ANY(%(tickers)s) AND trading_env = %(env)s AND UPPER(side) = 'BUY'
  AND timestamp >= %(start)s
"""


def build_creators(raw) -> list[dict]:
    """Creator-candidate verdict rows as dicts; held is True / False /
    None. Pure."""
    out = []
    for sid, ts, rel, new_id, pid, held in raw:
        flag = {"true": True, "false": False}.get(str(held).lower()) if held is not None else None
        out.append({"signal_id": sid, "timestamp": ts, "relation": rel,
                    "new_plan_id": PB._iint(new_id), "plan_id": PB._iint(pid), "held": flag})
    return out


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
    if in_quiet_window(now):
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

    sys.path.insert(0, db_root())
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
            cols = ("id", "ticker", "status", "source", "created_at", "closed_at",
                    "entry_price", "horizon_end")
            plans = [dict(zip(cols, row)) for row in cur.fetchall()]
            for p in plans:
                p["entry_price"] = PF._num(p["entry_price"])
            tickers = sorted({p["ticker"] for p in plans})
            cur.execute("SELECT ticker, date, high, low, close FROM price_history "
                        "WHERE ticker = ANY(%s) AND date >= %s ORDER BY ticker, date",
                        (tickers + [BENCH], since - timedelta(days=7)))
            bars: dict = {}
            for t, d, h, l, c in cur.fetchall():
                bars.setdefault(t, []).append({"date": d, "high": PF._num(h), "low": PF._num(l),
                                               "close": PF._num(c)})
            cur.execute(_CREATORS_SQL, {"tickers": tickers, "vstart": start - timedelta(days=1),
                                        "rels": list(CREATOR_RELATIONS)})
            creators = creator_flags(build_creators(cur.fetchall()))
            cur.execute(_LOTS_SQL, {"tickers": tickers, "env": args.env, "end": end})
            lots = [{"ticker": t, "entry_date": e, "exit_at": x, "orphaned_at": o}
                    for t, e, x, o in cur.fetchall()]
            cur.execute(_BUYS_SQL, {"tickers": tickers, "env": args.env, "start": start})
            buys = [{"trade_id": i, "ticker": t, "timestamp": ts, "price": PF._num(px),
                     "price_source": src} for i, t, ts, px, src in cur.fetchall()]
    finally:
        try:
            conn.rollback()
        finally:
            db._put_conn(conn)
    issues = bar_issues(bars)
    steps = split_step_flags(bars)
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
