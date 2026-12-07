"""Exit vs plan readout: each closed trade_outcomes row beside the trade plan
that was active for its ticker when it exited, with where the exit price
sat against the plan's target and invalidation.

Read-only engineering readout (pilot phase; limitations audit 2026-12-06
15:23 #1). Most real exits are stop, trail and target fills, which carry no
plan record of their own (the sale review's "plan at sale" covers only
routed model sales). This places every exit against the plan, so following
the plan can be told from leaving it. It applies no rule and no threshold.
Percentages and labels only: no price, share count, dollar value or
account id is printed.

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \
        scripts/exit_vs_plan_readout.py [--since 2026-11-02] [--json]

Definitions:
  - Exits: trade_outcomes rows in db.TRADING_ENV with exit_date at or after
    --since (New York date) and an exit_price. exit_source as stored
    (model_exit, model_trim_last, manual_sell, backstop_sell, broker_exit
    = a stop fill or a close at the broker, late_<intent>, ...; "?" when
    NULL).
  - Plan: the latest trade_plans row for the ticker and env created at or
    before the exit and either not closed before it (closed_at NULL or at or
    after exit_date), or closed by a verdict as INVALIDATE (close_reason
    INVALIDATED_REASON) within INVALIDATED_LOOKBACK_H hours before the exit,
    since a stop often fills shortly after the verdict closed its plan.
    "none" when there is no such row.
  - plan_state: active_at_exit, invalidated_before_exit (the second case
    above) or none.
  - invalidated_within_24h: whether any plan for the ticker and env was
    closed as INVALIDATE in the INVALIDATED_LOOKBACK_H hours before the
    exit, independent of the plan matched (a held name is re-seeded after an
    INVALIDATE close, and the newer plan then wins the match).
  - Known limit: plan levels are dollar figures as written, so a plan
    written before a stock split compares pre-split levels with a
    post-split exit (SNDK 8:1, 11-20).
  - exit_vs_entry_pct: exit price against the outcome's entry price.
  - to_target_pct / to_invalidation_pct: the plan level against the exit
    price, percent of the exit price (positive = the level is above it).
  - zone: at_or_above_target, at_or_below_invalidation, between,
    no_levels (the plan has neither), or no_plan.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
from collections import Counter
from datetime import date, datetime, time, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REQUIRED_PORT = "6543"
STATEMENT_TIMEOUT_MS = 60000
NY = ZoneInfo("America/New_York")
DEFAULT_SINCE = "2026-11-02"
INVALIDATED_REASON = "price at or below invalidation"   # agents/plans.py INVALIDATE close
INVALIDATED_LOOKBACK_H = 24
PLAN_STATES = ("active_at_exit", "invalidated_before_exit", "none")
ZONES = ("at_or_above_target", "between", "at_or_below_invalidation", "no_levels", "no_plan")


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) and f > 0 else None


def _pct(a, b):
    """a against b in percent of b, 2 dp; None when either is unknown."""
    a, b = _num(a), _num(b)
    return round((a - b) / b * 100, 2) if a is not None and b is not None else None


def zone_of(exit_price, target, invalidation, has_plan: bool) -> str:
    if not has_plan:
        return "no_plan"
    x, t, i = _num(exit_price), _num(target), _num(invalidation)
    if t is None and i is None:
        return "no_levels"
    if x is not None and t is not None and x >= t:
        return "at_or_above_target"
    if x is not None and i is not None and x <= i:
        return "at_or_below_invalidation"
    return "between"


def build_records(rows: list[dict]) -> list[dict]:
    """rows: outcome_id, ticker, exit_date, exit_source, entry_price,
    exit_price, plan_id, target_price, invalidation_price and, optionally,
    plan_closed_before_exit (bool). Pure."""
    recs = []
    for r in rows:
        has_plan = r.get("plan_id") is not None
        recs.append({
            "outcome_id": r["outcome_id"], "ticker": r.get("ticker"), "exit_date": r["exit_date"],
            "exit_source": r.get("exit_source") or "?", "plan_id": r.get("plan_id"),
            "plan_state": (("invalidated_before_exit" if r.get("plan_closed_before_exit")
                            else "active_at_exit") if has_plan else "none"),
            "invalidated_within_24h": bool(r.get("invalidated_within_24h")),
            "exit_vs_entry_pct": _pct(r.get("exit_price"), r.get("entry_price")),
            "to_target_pct": _pct(r.get("target_price"), r.get("exit_price")) if has_plan else None,
            "to_invalidation_pct": (_pct(r.get("invalidation_price"), r.get("exit_price"))
                                    if has_plan else None),
            "zone": zone_of(r.get("exit_price"), r.get("target_price"),
                            r.get("invalidation_price"), has_plan)})
    recs.sort(key=lambda x: (str(x["exit_date"]), x["outcome_id"]))
    return recs


def summarise(recs: list[dict]) -> dict:
    by = Counter((r["exit_source"], r["zone"]) for r in recs)
    sources = sorted({r["exit_source"] for r in recs})
    return {s: {"n": sum(v for (src, _), v in by.items() if src == s),
                **{z: by.get((s, z), 0) for z in ZONES}} for s in sources}


def render(recs: list[dict], summary: dict, since: date, env: str) -> str:
    hdr = ("outcome", "ticker", "exit (ET)", "exit_source", "plan", "plan state", "inval 24h",
           "exit vs entry %",
           "to target %", "to invalidation %", "zone")
    def p(v):
        return "-" if v is None else f"{v:+.2f}"
    rows = []
    for r in recs:
        ts = r["exit_date"]
        ts = (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)).astimezone(NY)
        rows.append((str(r["outcome_id"]), r["ticker"] or "?", ts.strftime("%m-%d %H:%M"),
                     r["exit_source"], str(r["plan_id"]) if r["plan_id"] is not None else "none",
                     r.get("plan_state", "none"),
                     "yes" if r.get("invalidated_within_24h") else "no",
                     p(r["exit_vs_entry_pct"]), p(r["to_target_pct"]),
                     p(r["to_invalidation_pct"]), r["zone"]))
    widths = [max(len(h), *(len(x[i]) for x in rows)) if rows else len(h)
              for i, h in enumerate(hdr)]
    fmt = lambda row: "  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip()
    lines = [f"Exit vs plan readout, env {env}, exits since {since} (New York dates)",
             "Engineering readout; percentages and labels only. Plan = the ticker's plan active "
             "at the exit.", "", fmt(hdr)]
    lines += [fmt(r) for r in rows] or ["(no rows)"]
    lines += ["", "Summary by exit_source (n; " + ", ".join(ZONES) + ")"]
    for s, v in summary.items():
        lines.append(f"  {s}: {v['n']}; " + ", ".join(f"{z} {v[z]}" for z in ZONES))
    if not summary:
        lines.append("  (no exits)")
    states = {s: sum(1 for r in recs if r.get("plan_state") == s) for s in PLAN_STATES}
    lines.append("Plan state: " + ", ".join(f"{s} {n}" for s, n in states.items())
                 + f" (invalidated_before_exit = closed as INVALIDATE within "
                 f"{INVALIDATED_LOOKBACK_H} h before the exit)")
    lines.append(f"Any plan closed as INVALIDATE in the {INVALIDATED_LOOKBACK_H} h before the exit: "
                 f"{sum(1 for r in recs if r.get('invalidated_within_24h'))} of {len(recs)}")
    return "\n".join(lines) + "\n"


_SQL = """
SELECT o.id, o.ticker, o.exit_date, o.exit_source, o.entry_price, o.exit_price,
       p.id, p.target_price, p.invalidation_price, p.closed_before_exit,
       COALESCE(inv.hit, false)
FROM trade_outcomes o
LEFT JOIN LATERAL (
    SELECT id, target_price, invalidation_price,
           (tp.closed_at IS NOT NULL AND tp.closed_at < o.exit_date) AS closed_before_exit
    FROM trade_plans tp
    WHERE tp.ticker = o.ticker AND tp.trading_env = o.trading_env
      AND tp.created_at <= o.exit_date
      AND (tp.closed_at IS NULL OR tp.closed_at >= o.exit_date
           OR (tp.close_reason = %(inval_reason)s
               AND tp.closed_at >= o.exit_date - make_interval(hours => %(lookback_h)s)))
    ORDER BY tp.created_at DESC LIMIT 1) p ON true
LEFT JOIN LATERAL (
    SELECT true AS hit FROM trade_plans ti
    WHERE ti.ticker = o.ticker AND ti.trading_env = o.trading_env
      AND ti.close_reason = %(inval_reason)s
      AND ti.closed_at < o.exit_date
      AND ti.closed_at >= o.exit_date - make_interval(hours => %(lookback_h)s)
    LIMIT 1) inv ON true
WHERE o.trading_env = %(env)s AND o.exit_date IS NOT NULL AND o.exit_price IS NOT NULL
  AND o.exit_date >= %(start)s
ORDER BY o.exit_date, o.id
"""


def _fetch(since: date, env: str) -> list[dict]:
    """Exits since `since` with the plan active at each, read-only. db must
    be importable (main puts the deployed clone on sys.path; weekly_readouts
    runs inside it)."""
    import db
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = %s", (STATEMENT_TIMEOUT_MS,))
            cur.execute(_SQL, {"env": env, "start": datetime.combine(since, time(0), tzinfo=NY),
                               "inval_reason": INVALIDATED_REASON,
                               "lookback_h": INVALIDATED_LOOKBACK_H})
            cols = ("outcome_id", "ticker", "exit_date", "exit_source", "entry_price",
                    "exit_price", "plan_id", "target_price", "invalidation_price",
                    "plan_closed_before_exit", "invalidated_within_24h")
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    finally:
        try:
            conn.rollback()
        finally:
            db._put_conn(conn)
    return rows


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--since", default=DEFAULT_SINCE, help="YYYY-MM-DD, New York date")
    ap.add_argument("--json", action="store_true", help="machine output instead of the table")
    args = ap.parse_args(argv)
    if os.getenv("SUPABASE_PORT", "") != REQUIRED_PORT:
        print(f"SUPABASE_PORT must be {REQUIRED_PORT} (the transaction pooler); not reading.",
              file=sys.stderr)
        return 2
    try:
        since = date.fromisoformat(args.since)
    except ValueError:
        print("--since must be YYYY-MM-DD.", file=sys.stderr)
        return 2
    cwd = os.getcwd()
    sys.path.insert(0, cwd if os.path.isfile(os.path.join(cwd, "db.py")) else ROOT)
    import db
    if not os.getenv("SUPABASE_HOST"):
        print("No SUPABASE_HOST after importing db (no .env beside it?); run with "
              "env -C ~/Desktop/trading_bot. Not connecting.", file=sys.stderr)
        return 2
    env = db.TRADING_ENV
    recs = build_records(_fetch(since, env))
    summary = summarise(recs)
    if args.json:
        print(json.dumps({"env": env, "since": since.isoformat(), "records": recs,
                          "summary": summary}, indent=1, default=str))
    else:
        print(render(recs, summary, since, env), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
