"""Book and account readout (engineering readout, not a study result):
daily return series for the live account and for every recorded book plan
(stage book_plan), each against SPY, QQQ and XLK, plus a Fama-French
5-factor regression (Newey-West standard errors) on each series.

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \\
        scripts/book_readout.py [--since 2026-08-16] [--size live] [--scorer conviction]
                                [--borrow-fee 0] [--momentum] [--json FILE] [--out FILE]

Series:
  account  last in-session portfolio snapshot per session, close to close;
           days moving more than --flow-flag percent are listed as possible
           deposits/withdrawals and left out.
  books    each (book, scorer, grouping) at --size (default live): the plan
           recorded on session d is held from close(d) to the next close.
           Shorts pay the borrow fee recorded that day (stage
           borrow_snapshot, IBKR's indicative rate); a name or day without
           one pays --borrow-fee (annual percent; 0 unless given). A planned short while short_allowed is False still
           counts here: the series is what the plan would have returned.
Factor regression: excess over the factor file's RF by default (--raw to
regress the raw series); the Newey-West lag is the plug-in rule unless
--lag. The factor file ends about a month before today, so the regression
covers fewer days than the return series; the readout prints both spans.
What counts as success (significance level, which test) is not decided
here.

Read-only: SUPABASE_PORT must be 6543. One READ ONLY transaction, then
rolled back. Prints percents, ratios and counts; no account values.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from books import factors as F  # noqa: E402
from books import measure as M  # noqa: E402

NY = ZoneInfo("America/New_York")
BENCHES = ("SPY", "QQQ", "XLK")
RTH_CLOSE = time(16, 0)
STATEMENT_TIMEOUT_MS = 20000
# Bars are read from this many days before --since, so the session before the
# first account snapshot is known and the first one-session return is kept.
BAR_LEAD_DAYS = 10


def _fetch(since: date, env: str):
    import db
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}")
            cur.execute("SELECT timestamp, total_value FROM portfolio_snapshots "
                        "WHERE trading_env = %s AND timestamp >= %s ORDER BY timestamp",
                        (env, datetime.combine(since, time(0), NY)))
            snaps = cur.fetchall()
            cur.execute("SELECT ts, extra_json FROM activity_feed WHERE stage = 'book_plan' "
                        "AND ts >= %s ORDER BY ts", (datetime.combine(since, time(0), NY),))
            plans = [(ts, x) for ts, x in cur.fetchall()
                     if isinstance(x, dict) and x.get("env") in (env, None)]
            cur.execute("SELECT extra_json FROM activity_feed WHERE stage = 'borrow_snapshot' "
                        "AND ts >= %s ORDER BY ts", (datetime.combine(since, time(0), NY),))
            fees = borrow_rates([x for (x,) in cur.fetchall()], env)
            tickers = sorted({h["ticker"] for _, x in plans for p in (x.get("sizes") or {}).values()
                              for h in p.get("holdings", [])} | set(BENCHES))
            cur.execute("SELECT ticker, date, close FROM price_history WHERE ticker = ANY(%s) "
                        "AND date >= %s ORDER BY ticker, date",
                        (tickers, since - timedelta(days=BAR_LEAD_DAYS)))
            bars = defaultdict(list)
            for t, d, c in cur.fetchall():
                bars[t].append({"date": str(d), "close": float(c) if c is not None else None})
        conn.rollback()
        return snaps, plans, bars, fees
    finally:
        db._put_conn(conn)


def borrow_rates(rows: list, env: str) -> dict[str, dict[str, float]]:
    """{day: {ticker: annual fee percent}} from borrow_snapshot rows; a name
    listed without a fee is left out (it falls back)."""
    out = {}
    for x in rows:
        if isinstance(x, dict) and x.get("env") in (env, None) and x.get("snapshot_date"):
            out[x["snapshot_date"]] = {t: float(r[0]) for t, r in (x.get("rates") or {}).items()
                                       if r and r[0] is not None}
    return out


def account_values(snaps) -> dict[str, float]:
    """Last snapshot at or before 16:00 ET per ET date (in-session close)."""
    out = {}
    for ts, v in snaps:
        local = ts.astimezone(NY)
        if local.weekday() >= 5 or local.time() > RTH_CLOSE or v is None:
            continue
        out[local.date().isoformat()] = float(v)
    return out


def through_last_bar(values: dict[str, float], sessions: list[str]) -> dict[str, float]:
    """Account values up to the last session the benchmarks have a bar for:
    before the nightly refresh today's account value has no benchmark bar."""
    return {d: v for d, v in values.items() if sessions and d <= sessions[-1]}


def _fmt(x, nd=2, pct=False):
    if x is None:
        return "n/a"
    return f"{x:+.{nd}f}%" if pct else f"{x:.{nd}f}"


def regression_block(name, series, fs, excess, lag, momentum):
    cols = F.FF5_COLUMNS + (("mom",) if momentum else ())
    ds = M.to_dates(series)
    usable = [d for d in ds if d in fs.rows and all(c in fs.rows[d] for c in cols)]
    if len(usable) <= len(cols) + 3:
        return [f"- {name}: {len(usable)} days overlap the factor file (through {fs.last_date}); "
                "too few to regress"]
    res = F.factor_regression(ds, fs, columns=cols, excess=excess, lag=lag)
    lines = [f"- **{name}**: N={res.n} ({res.start}..{res.end}), Newey-West lag {res.lag}, "
             f"R²={res.r2:.3f}"]
    a = res.row("alpha")
    lines.append(f"  - alpha {a['coef'] * 100:+.4f}%/day ({a['coef'] * 25200:+.2f}%/yr), "
                 f"t={a['t']:.2f}, p={a['p']:.3f}; min. detectable alpha at 5%/80% power: "
                 f"{F.min_detectable_alpha(res.resid_sd, res.n) * 25200:.1f}%/yr")
    for c in cols:
        r = res.row(c)
        lines.append(f"  - {c}: {r['coef']:+.3f} (t={r['t']:.2f}, p={r['p']:.3f})")
    return lines


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2026-08-16")
    ap.add_argument("--env", default="live")
    ap.add_argument("--size", default="live")
    ap.add_argument("--scorer", default=None, help="only this scorer (default: all)")
    ap.add_argument("--borrow-fee", type=float, default=0.0)
    ap.add_argument("--flow-flag", type=float, default=8.0)
    ap.add_argument("--raw", action="store_true", help="regress raw returns, not excess over RF")
    ap.add_argument("--lag", type=int, default=None)
    ap.add_argument("--momentum", action="store_true")
    ap.add_argument("--refresh-factors", action="store_true")
    ap.add_argument("--json")
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    if os.getenv("SUPABASE_PORT") != "6543":
        sys.exit("SUPABASE_PORT must be 6543 (transaction pooler)")
    since = date.fromisoformat(a.since)
    snaps, plans, bars, fees = _fetch(since, a.env)

    rets = {t: M.returns_from_closes(b) for t, b in bars.items()}
    sessions = sorted(rets.get("SPY", {}))
    bench = {b: rets.get(b, {}) for b in BENCHES}
    fs = F.load_factors(include_momentum=a.momentum, refresh=a.refresh_factors)
    rf = {d.isoformat(): v["rf"] for d, v in fs.rows.items() if "rf" in v}

    series = {}
    acct, flagged, starts = M.account_series(
        through_last_bar(account_values(snaps), sessions), a.flow_flag)
    series["account"] = acct
    acct_bench = {b: M.interval_returns(bench[b], starts, sessions) for b in BENCHES}
    acct_rf = M.interval_returns(rf, starts, sessions)
    one_day = M.single_session(starts, sessions)
    multi = len(acct) - len(one_day & set(acct))

    grouped = defaultdict(dict)
    for ts, x in plans:
        if a.scorer and x.get("scorer") != a.scorer:
            continue
        p = (x.get("sizes") or {}).get(a.size)
        if p is None:
            continue
        key = f"{x['book']} / {x['scorer']}" + (f" / {x['grouping']}" if x.get("grouping") else "")
        grouped[key][x["snapshot_date"]] = p.get("holdings", [])
    missing, fee_use = {}, {}
    for key, by_day in sorted(grouped.items()):
        series[key] = M.book_series(by_day, rets, sessions, a.borrow_fee, fees, fee_use)
        missing[key] = len(M.missing_returns(by_day, rets, sessions))

    out = [f"# Book and account readout ({a.env}), since {a.since}", "",
           f"Size: {a.size}. Borrow fee on shorts: recorded IBKR indicative rate on "
           f"{fee_use.get('recorded', 0)} short position-days (summed over all books), "
           f"{a.borrow_fee}%/yr on the other {fee_use.get('fallback', 0)}. Factor file through "
           f"{fs.last_date} (sha {', '.join(s[:12] for s in fs.shas.values())}). "
           "Engineering readout, not a study result.", ""]
    if multi:
        out.append(f"Account: {multi} of {len(acct)} returns span more than one session (snapshot "
                   "gaps); benchmarks are compounded over the same spans, and the regression "
                   "uses single-session returns only.")
        out.append("")
    if flagged:
        out.append(f"Account days left out as possible deposits/withdrawals (> {a.flow_flag}%): "
                   + ", ".join(flagged))
        out.append("")
    out += ["## Returns vs benchmarks", "",
            "| series | days | total | ann. vol | Sharpe | max DD | "
            + " | ".join(f"{b} total | β {b} | IR vs {b}" for b in BENCHES) + " |",
            "|---" * (6 + 3 * len(BENCHES)) + "|"]
    js = {}
    for name, s in series.items():
        st = M.stats(s, acct_bench, acct_rf) if name == "account" else M.stats(s, bench, rf)
        js[name] = st
        if not st.get("n"):
            out.append(f"| {name} | 0 | " + " | ".join(["n/a"] * (4 + 3 * len(BENCHES))) + " |")
            continue
        cells = [name, str(st["n"]), _fmt(st["total_return_pct"], pct=True),
                 _fmt(st["ann_vol_pct"], 1), _fmt(st["sharpe"]), _fmt(st["max_drawdown_pct"], pct=True)]
        for b in BENCHES:
            bb = st["bench"].get(b)
            cells += ([_fmt(bb["bench_total_return_pct"], pct=True), _fmt(bb["beta"]),
                       _fmt(bb["info_ratio"])] if bb else ["n/a"] * 3)
        out.append("| " + " | ".join(cells) + " |")
    if any(missing.values()):
        out += ["", "Held-name days with no cached return (counted as 0): "
                + ", ".join(f"{k}: {v}" for k, v in missing.items() if v)]
    out += ["", "## Fama-French regression"
            + (" (+ momentum)" if a.momentum else "")
            + (" on raw returns" if a.raw else " on returns in excess of RF"), ""]
    for name, s in series.items():
        if name == "account":
            s = {d: v for d, v in s.items() if d in one_day}
        out += regression_block(name, s, fs, not a.raw, a.lag, a.momentum)
    text = "\n".join(out) + "\n"
    print(text)
    if a.out:
        with open(a.out, "w") as f:
            f.write(text)
    if a.json:
        with open(a.json, "w") as f:
            json.dump({"stats": js, "flagged": flagged, "factor_shas": fs.shas}, f, default=str, indent=1)


if __name__ == "__main__":
    main()
