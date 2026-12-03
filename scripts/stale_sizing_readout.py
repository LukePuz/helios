"""Stale-sized buys that passed the drift guard: IBKR's delayed "fresh" bar,
Yahoo's 1-minute bar, and the fill's risk per share (audit 2026-11-25-2256 /
roadmap 04fe; record only).

One row per stale_sizing_drift activity row (execution.
_stale_sizing_drift_shadow), joined
  - by approval_id and the gap / price attempt numbers to its
    stale_sizing_yahoo row (tasks.stale_sizing_yahoo_shadow): Yahoo's
    last 1-minute bar at or before execution's quote read, its age, and the
    % gap of its close to the sizing price and to IBKR's fresh price;
  - by approval_id to the fill's trade_outcomes row, on the approval's
    latest drift row only: fill_risk_per_share (the fill minus the
    stop placed for the lot) against planned_risk_per_share (the sizing
    price minus the sizing stop), as fill_rps_vs_planned_pct.
Beside the actual at-fill change it shows the drift row's estimate at the
fresh price (risk_per_share_change_pct, at the anchored stop).

A second section covers the brief side (audit 2026-11-26-0056 #4): one row
per event verdict whose brief price was a stale daily-bar fallback in regular
hours, keyed on ticker + brief_built_at:
  - the verdict's provenance.trigger: the brief_price_yahoo marker (queued /
    not_queued, its error), brief_price_quote_source, brief_price_is_stale,
    brief_price_age_s;
  - its brief_price_yahoo activity row (tasks.brief_price_yahoo_shadow):
    Yahoo's last 1-minute bar at or before brief_built_at, its age, whether
    it started in regular hours, the % gap of its close to the brief price,
    and the queue delay.
A routing row can carry the same trigger; the verdict is the key's first
signals row outside db._NON_ANALYST_SIGNALS (signal_rows: how many). The
brief_price_yahoo row carries no env key, so a row with no marker in this
env is listed as "no marker" (it may be another env's).

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python scripts/stale_sizing_readout.py [--env live] [--out FILE]

Read-only: SUPABASE_PORT must be 6543 (the transaction pooler); SET
TRANSACTION READ ONLY, then rollback. Prints percentages, ages and counts
only: no prices, share counts or account figures. Descriptive: no
thresholds; what any of it should change is a study choice.
"""
from __future__ import annotations

import argparse
import os
import statistics
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

REQUIRED_PORT = "6543"

DRIFT_SQL = ("SELECT ts, ticker, extra_json FROM activity_feed WHERE stage = 'stale_sizing_drift' "
             "AND COALESCE(extra_json->>'env', %(env)s) = %(env)s ORDER BY ts")
YAHOO_SQL = ("SELECT ts, ticker, extra_json FROM activity_feed WHERE stage = 'stale_sizing_yahoo' "
             "AND COALESCE(extra_json->>'env', %(env)s) = %(env)s ORDER BY ts")
OUTCOMES_SQL = ("SELECT approval_id, planned_risk_per_share, fill_risk_per_share FROM trade_outcomes "
                "WHERE trading_env = %(env)s AND approval_id = ANY(%(ids)s)")
BRIEF_SQL = ("SELECT ts, ticker, extra_json FROM activity_feed WHERE stage = 'brief_price_yahoo' "
             "AND COALESCE(extra_json->>'env', %(env)s) = %(env)s ORDER BY ts")
BRIEF_VERDICT_SQL = (
    "SELECT symbol, timestamp, signal, provenance->'trigger'->>'brief_built_at' AS brief_built_at, "
    "provenance->'trigger'->'brief_price_yahoo' AS marker, "
    "provenance->'trigger'->>'brief_price_quote_source' AS quote_source, "
    "provenance->'trigger'->>'brief_price_is_stale' AS is_stale, "
    "provenance->'trigger'->>'brief_price_age_s' AS brief_price_age_s FROM signals "
    "WHERE trading_env = %(env)s "
    "AND jsonb_typeof(provenance->'trigger'->'brief_price_yahoo') = 'object' ORDER BY timestamp")


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _aid(v):
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _attempt_key(ex: dict) -> tuple:
    """(approval_id, gap_retry_attempt, price_retry_attempt): one execution
    of one approval. Rows written before the attempts were on the Yahoo
    row have None there."""
    return (_aid(ex.get("approval_id")), _aid(ex.get("gap_retry_attempt")),
            _aid(ex.get("price_retry_attempt")))


def build_rows(drift: list[dict], yahoo: list[dict], outcomes: list[dict]) -> list[dict]:
    """drift / yahoo: activity rows {ts, ticker, extra_json}, oldest first;
    outcomes: {approval_id, planned_risk_per_share, fill_risk_per_share}.
    One row per drift row. Its Yahoo row is the one with the same approval
    and attempt numbers (yahoo_rows: how many matched). The fill is joined
    by approval only, onto the approval's latest drift row: one approval
    can write a drift row per gap re-check, and only one execution filled
    (the earlier ones read filled False, fill_on_later_row True)."""
    ys: dict = {}
    for y in yahoo:
        ys.setdefault(_attempt_key(y.get("extra_json") or {}), []).append(y)
    outs = {_aid(o.get("approval_id")): o for o in outcomes}
    last = {}
    for i, d in enumerate(drift):
        last[_aid((d.get("extra_json") or {}).get("approval_id"))] = i
    rows = []
    for i, d in enumerate(drift):
        ex = d.get("extra_json") or {}
        aid = _aid(ex.get("approval_id"))
        ylist = ys.get(_attempt_key(ex), []) if aid is not None else []
        y = (ylist[0].get("extra_json") or {}) if ylist else {}
        fill_row = outs.get(aid) if aid is not None else None
        o = fill_row if last.get(aid) == i else None
        planned = _num((o or {}).get("planned_risk_per_share"))
        fill = _num((o or {}).get("fill_risk_per_share"))
        actual = round((fill / planned - 1) * 100, 2) if planned and fill is not None and planned > 0 else None
        est = _num(ex.get("risk_per_share_change_pct"))
        rows.append({
            "ts": d.get("ts"), "ticker": d.get("ticker"), "approval_id": aid,
            "action": ex.get("action"), "reasons": "/".join(ex.get("reasons") or []),
            "drift_pct": _num(ex.get("drift_pct")), "fresh_age_min": _num(ex.get("fresh_age_min")),
            "fresh_source": ex.get("fresh_source"), "stop_anchored": ex.get("stop_anchored"),
            "yahoo_rows": len(ylist), "yahoo_status": y.get("status") if ylist else None,
            "yahoo_bar_age_s": _num(y.get("bar_age_s")), "yahoo_bar_in_rth": y.get("bar_in_rth"),
            "yahoo_vs_sizing_pct": _num(y.get("yahoo_vs_sizing_pct")),
            "yahoo_vs_fresh_pct": _num(y.get("yahoo_vs_fresh_pct")),
            "gap_retry_attempt": _aid(ex.get("gap_retry_attempt")),
            "price_retry_attempt": _aid(ex.get("price_retry_attempt")),
            "filled": o is not None, "fill_on_later_row": fill_row is not None and o is None,
            "est_rps_change_pct": est,
            "fill_rps_vs_planned_pct": actual,
            "fill_minus_est_pct": round(actual - est, 2) if actual is not None and est is not None else None,
        })
    return rows


_DIST = ("drift_pct", "fresh_age_min", "yahoo_bar_age_s", "yahoo_vs_sizing_pct",
         "yahoo_vs_fresh_pct", "est_rps_change_pct", "fill_rps_vs_planned_pct", "fill_minus_est_pct")


def _fmt(v, pct=True):
    if v is None:
        return "n/a"
    return f"{v:+.2f}%" if pct else f"{v:.1f}"


def render(rows: list[dict], env: str) -> str:
    from collections import Counter
    L = [f"# Stale-sized buys past the drift guard ({env})", ""]
    st = Counter(r["yahoo_status"] or "no row" for r in rows)
    L.append(f"{len(rows)} stale_sizing_drift rows; {sum(r['filled'] for r in rows)} with a fill row; "
             f"Yahoo rows by status: {dict(sorted(st.items()))}.")
    L.append("")
    L.append("| field | n | min | median | max |")
    L.append("|---|---|---|---|---|")
    for k in _DIST:
        vals = [r[k] for r in rows if r[k] is not None]
        pct = not k.endswith(("_age_min", "_age_s"))
        if vals:
            L.append(f"| {k} | {len(vals)} | {_fmt(min(vals), pct)} | "
                     f"{_fmt(statistics.median(vals), pct)} | {_fmt(max(vals), pct)} |")
        else:
            L.append(f"| {k} | 0 | n/a | n/a | n/a |")
    L.append("")
    L.append("| ts (UTC) | ticker | approval | gap/price attempt | action | reasons | drift | "
             "fresh age min | Yahoo | bar age s | Yahoo vs sizing | Yahoo vs fresh | est rps change | "
             "fill rps vs planned |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        ts = r["ts"].strftime("%Y-%m-%d %H:%M:%S") if hasattr(r["ts"], "strftime") else str(r["ts"])
        fill = "later row" if r["fill_on_later_row"] else _fmt(r["fill_rps_vs_planned_pct"])
        L.append(f"| {ts} | {r['ticker']} | {r['approval_id']} | "
                 f"{r['gap_retry_attempt']}/{r['price_retry_attempt']} | {r['action']} | {r['reasons']} | "
                 f"{_fmt(r['drift_pct'])} | {_fmt(r['fresh_age_min'], False)} | {r['yahoo_status'] or 'no row'} | "
                 f"{_fmt(r['yahoo_bar_age_s'], False)} | {_fmt(r['yahoo_vs_sizing_pct'])} | "
                 f"{_fmt(r['yahoo_vs_fresh_pct'])} | {_fmt(r['est_rps_change_pct'])} | {fill} |")
    return "\n".join(L) + "\n"


def _brief_key(ticker, built_at) -> tuple:
    return (str(ticker or "").upper(), str(built_at) if built_at else None)


def build_brief_rows(brief: list[dict], verdicts: list[dict], non_analyst=()) -> list[dict]:
    """brief: brief_price_yahoo activity rows {ts, ticker, extra_json};
    verdicts: signals rows {symbol, timestamp, signal, brief_built_at,
    marker, quote_source, is_stale, brief_price_age_s} with a marker. Each
    oldest first. One row per ticker + brief_built_at in either: the
    verdict's trigger fields (marker "no marker" when no signals row in this
    env has it) and the first activity row's Yahoo fields (yahoo_rows: how
    many share the key; status "no row" when none)."""
    skip = set(non_analyst)
    vs: dict = {}
    for v in verdicts:
        vs.setdefault(_brief_key(v.get("symbol"), v.get("brief_built_at")), []).append(v)
    ys: dict = {}
    for y in brief:
        ex = y.get("extra_json") or {}
        ys.setdefault(_brief_key(y.get("ticker"), ex.get("brief_built_at")), []).append(y)
    rows = []
    for key in sorted(set(vs) | set(ys), key=lambda k: (k[1] or "", k[0])):
        vlist, ylist = vs.get(key, []), ys.get(key, [])
        v = next((x for x in vlist if x.get("signal") not in skip), vlist[0] if vlist else None)
        m = (v or {}).get("marker")
        m = m if isinstance(m, dict) else {}
        y = (ylist[0].get("extra_json") or {}) if ylist else {}
        rows.append({
            "ticker": key[0], "brief_built_at": key[1], "signal": (v or {}).get("signal"),
            "signal_rows": len(vlist),
            "marker": m.get("status") if v else "no marker", "marker_error": m.get("error"),
            "quote_source": (v or {}).get("quote_source"), "is_stale": (v or {}).get("is_stale"),
            "brief_price_age_s": _num((v or {}).get("brief_price_age_s")),
            "yahoo_rows": len(ylist), "yahoo_status": y.get("status") if ylist else "no row",
            "yahoo_error": y.get("error"), "bar_age_s": _num(y.get("bar_age_s")),
            "bar_in_rth": y.get("bar_in_rth"), "yahoo_vs_brief_pct": _num(y.get("yahoo_vs_brief_pct")),
            "queue_delay_s": _num(y.get("queue_delay_s")), "elapsed_s": _num(y.get("elapsed_s")),
        })
    return rows


_BRIEF_DIST = ("brief_price_age_s", "bar_age_s", "yahoo_vs_brief_pct", "queue_delay_s", "elapsed_s")


def render_brief(rows: list[dict], env: str) -> str:
    from collections import Counter
    L = [f"# Stale daily-bar brief prices beside Yahoo's 1-minute bar ({env})", ""]
    pairs = Counter((r["marker"] or "n/a", r["yahoo_status"] or "n/a") for r in rows)
    L.append(f"{len(rows)} ticker + brief_built_at keys; by marker / Yahoo row status: "
             f"{dict(sorted(pairs.items()))}.")
    L.append("")
    L.append("| field | n | min | median | max |")
    L.append("|---|---|---|---|---|")
    for k in _BRIEF_DIST:
        vals = [r[k] for r in rows if r[k] is not None]
        pct = k.endswith("_pct")
        if vals:
            L.append(f"| {k} | {len(vals)} | {_fmt(min(vals), pct)} | "
                     f"{_fmt(statistics.median(vals), pct)} | {_fmt(max(vals), pct)} |")
        else:
            L.append(f"| {k} | 0 | n/a | n/a | n/a |")
    L.append("")
    L.append("| brief built (UTC) | ticker | signal | signal rows | marker | quote source | stale | "
             "brief price age s | Yahoo | bar age s | bar in RTH | Yahoo vs brief | queue delay s |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for r in rows:
        status = r["yahoo_status"] + (f" ({r['yahoo_error']})" if r["yahoo_error"] else "")
        marker = (r["marker"] or "n/a") + (f" ({r['marker_error']})" if r["marker_error"] else "")
        L.append(f"| {(r['brief_built_at'] or 'n/a')[:19]} | {r['ticker']} | {r['signal'] or 'n/a'} | "
                 f"{r['signal_rows']} | {marker} | {r['quote_source'] or 'n/a'} | "
                 f"{r['is_stale'] if r['is_stale'] is not None else 'n/a'} | "
                 f"{_fmt(r['brief_price_age_s'], False)} | {status} | {_fmt(r['bar_age_s'], False)} | "
                 f"{r['bar_in_rth'] if r['bar_in_rth'] is not None else 'n/a'} | "
                 f"{_fmt(r['yahoo_vs_brief_pct'])} | {_fmt(r['queue_delay_s'], False)} |")
    return "\n".join(L) + "\n"


def fetch_brief(conn, env: str) -> tuple[list, list]:
    """The brief side's two reads in one read-only transaction, rolled back."""
    def rows(cur, sql, params):
        cur.execute(sql, params)
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = 30000")
            brief = rows(cur, BRIEF_SQL, {"env": env})
            verdicts = rows(cur, BRIEF_VERDICT_SQL, {"env": env})
    finally:
        conn.rollback()
    return brief, verdicts


def fetch(conn, env: str) -> tuple[list, list, list]:
    """The three reads in one read-only transaction, rolled back."""
    def rows(cur, sql, params):
        cur.execute(sql, params)
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = 30000")
            drift = rows(cur, DRIFT_SQL, {"env": env})
            yahoo = rows(cur, YAHOO_SQL, {"env": env})
            ids = sorted({a for a in (_aid((d.get("extra_json") or {}).get("approval_id"))
                                      for d in drift) if a is not None})
            outs = rows(cur, OUTCOMES_SQL, {"env": env, "ids": ids}) if ids else []
    finally:
        conn.rollback()
    return drift, yahoo, outs


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Stale-sized buys past the drift guard")
    ap.add_argument("--env", help="trading env (default config.TRADING_ENV)")
    ap.add_argument("--out", help="write the markdown here instead of stdout")
    args = ap.parse_args(argv)
    if os.getenv("SUPABASE_PORT", "") != REQUIRED_PORT:
        print(f"SUPABASE_PORT must be {REQUIRED_PORT} (the transaction pooler); not reading.",
              file=sys.stderr)
        return 2
    import config
    import db
    env = args.env or config.TRADING_ENV
    conn = db._get_conn()
    try:
        drift, yahoo, outs = fetch(conn, env)
        brief, verdicts = fetch_brief(conn, env)
    finally:
        db._put_conn(conn)
    text = (render(build_rows(drift, yahoo, outs), env) + "\n"
            + render_brief(build_brief_rows(brief, verdicts,
                                            getattr(db, "_NON_ANALYST_SIGNALS", ())), env))
    if args.out:
        with open(args.out, "w") as f:
            f.write(text)
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
