"""How many trades would the long-only portfolio book make, and what would
IBKR charge for them? (engineering readout: order counts, fees as a percent of
the account, turnover, names held and percent invested; it prints no return or
account value, and it is not a study analysis)

For every session it rebuilds the book's target the way the nightly record
does (books/planner.py: each name's latest verdict at most 14 days old, read
as of 17:10 New York time that day, that day's closes), then carries the
holdings forward with books/rebalance.py: orders fill at the next session's
open. Every scorer, two fictional account sizes and three trading rules are
shown; which to use is not decided here.

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python <path>/scripts/book_rebalance_readout.py --since 2026-11-16

Limits: today's watchlist is used for every past session; prices are on
today's split basis; the spread and slippage are not counted; stops, halts and the
entry gates are not applied. Read-only.
"""
from __future__ import annotations

import argparse
import os
import sys
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

NY = ZoneInfo("America/New_York")
PLAN_TIME = time(17, 10)
# What IBKR charged on this account's eight recorded orders (activity_feed
# stage order_commission, 2026-11-10 to 12-24): 1 USD an order, at most 1% of
# the order's value; the sale fees of about a cent are left out.
FEE_USD, FEE_MAX_SHARE = 1.0, 0.01
SESSIONS_A_YEAR = 252
SIZES = {"2k": 2_000.0, "25k": 25_000.0}
RULES = {"every change": {}, "outside a band (25% of target or 1.5 points)": {"band_rel": 0.25, "band_abs": 1.5},
         "every 5th session": {"every": 5}}


def verdicts_as_of(rows, at: datetime, max_age_days: float) -> dict:
    """{ticker: verdict} from rows sorted by time: each ticker's last one at
    or before `at`, not older than max_age_days."""
    out = {}
    for v in rows:
        if v["timestamp"] > at:
            break
        out[v["ticker"]] = v
    oldest = at - timedelta(days=max_age_days)
    return {t: v for t, v in out.items() if v["timestamp"] >= oldest}


def targets(rows, sessions, closes, groups, scorer, value, exclude) -> dict[str, list[dict]]:
    """{session: [{"ticker", "shares", "target_pct"}]} under the nightly rules."""
    from books import planner, plans
    out = {}
    for s in sessions:
        at = datetime.combine(date.fromisoformat(s), PLAN_TIME, NY)
        now = verdicts_as_of(rows, at, planner.VERDICT_MAX_AGE_DAYS)
        scores = planner.eligible_scores(now, scorer, at, exclude=exclude)
        if not scores:
            continue
        p = plans.plan_portfolio(scores, closes.get(s) or {}, value, n_target=planner.PORTFOLIO_N_TARGET,
                                 floor_pct=planner.PORTFOLIO_FLOOR_PCT, cap_pct=planner.PORTFOLIO_CAP_PCT,
                                 cash_buffer_pct=planner.PORTFOLIO_CASH_BUFFER_PCT, groups=groups)
        out[s] = [{"ticker": h.ticker, "shares": h.shares, "target_pct": h.target_pct} for h in p.holdings]
    return out


def line(sim: dict) -> str:
    days = sim["days"][1:]                        # day 0 only decides
    n = len(days) or 1
    later = sum(len(d["filled"]) for d in days[1:])
    fee = sum(min(FEE_USD, FEE_MAX_SHARE * o["shares"] * o["price"]) / d["value"]
              for d in days[1:] for o in d["filled"]) / max(n - 1, 1)
    return (f"{sim['orders']:>4} orders ({len(days[0]['filled']) if days else 0} to start, then "
            f"{later / max(n - 1, 1):.1f} a session), fees {100 * fee:.3f}% of the account a session "
            f"({100 * fee * SESSIONS_A_YEAR:.0f}% a year at this pace), turnover {sim['turnover_pct'] / n:.0f}% a session, "
            f"{sum(d['names'] for d in days) / n:.1f} names, "
            f"{sum(d['invested_pct'] or 0 for d in days) / n:.0f}% invested")


def _fetch(since: date):
    import db
    from knowledge_loader import get_all_tickers, get_etf_tickers
    from books import planner
    watch = list(get_all_tickers())
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = 30000")
            cur.execute("SELECT symbol, timestamp, signal, confidence, decision->>'model_action', "
                        "decision->'model_output' FROM signals WHERE trading_env = %s AND symbol = ANY(%s) "
                        "AND signal NOT IN %s AND timestamp >= %s ORDER BY timestamp, id",
                        (db.TRADING_ENV, watch, db._NON_ANALYST_SIGNALS,
                         datetime.combine(since, time(0), NY) - timedelta(days=planner.VERDICT_MAX_AGE_DAYS)))
            rows = [{"ticker": t, "timestamp": ts, "signal": s, "model_action": a, "model_output": mo,
                     "conviction": round(float(c or 0) * 10) if c is not None else None}
                    for t, ts, s, c, a, mo in cur.fetchall()]
            cur.execute("SELECT ticker, date, open, close FROM price_history WHERE ticker = ANY(%s) "
                        "AND date >= %s", (watch + ["SPY"], since))
            opens, closes = defaultdict(dict), defaultdict(dict)
            for t, d, o, c in cur.fetchall():
                if o is not None:
                    opens[str(d)][t] = float(o)
                if c is not None:
                    closes[str(d)][t] = float(c)
        conn.rollback()
    finally:
        db._put_conn(conn)
    sessions = sorted(s for s in closes if "SPY" in closes[s])
    groups = {t: v["industry"] for t, v in (db.get_industry_beta_bulk(watch) or {}).items() if v.get("industry")}
    return rows, sessions, opens, closes, groups, set(get_etf_tickers())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--since", type=date.fromisoformat, required=True)
    a = ap.parse_args(argv)
    if os.getenv("SUPABASE_PORT") != "6543":
        sys.exit("run with SUPABASE_PORT=6543 (the transaction pooler)")
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.getcwd(), ".env"))
    from books import rebalance, scoring
    rows, sessions, opens, closes, groups, etfs = _fetch(a.since)
    print(f"{len(sessions)} sessions {sessions[0]}..{sessions[-1]}, {len(rows)} verdicts")
    for label, value in SIZES.items():
        for scorer in scoring.SCORERS:
            plan = targets(rows, sessions, closes, groups, scorer, value, etfs)
            print(f"\n{label} account, scorer {scorer}")
            for name, kw in RULES.items():
                print(f"  {name:<46} {line(rebalance.simulate(plan, sessions, opens, closes, value, **kw))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
