"""Model-flag sale review: each TRIM / EXIT / SELL approval, and each sale the
sell guard stopped, next to the analyst verdicts on either side of it.

Read-only engineering readout (pilot phase). Rule-routed sales carry
risk_json.trim_exit on their pending_approvals row (agents/crew.py, the
`sizing["trim_exit"] = ...` write in the sell branch of route_approval);
sales on the analyst model's own flag don't. This makes reviewing each
model-flag sale a lookup. It applies no rule and no threshold. Labels,
convictions, ids and hours only: no price, share count, dollar value or
account id is printed.

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \
        scripts/model_flag_sale_review.py [--since 2026-12-07] [--until YYYY-MM-DD] [--json]

Definitions:
  - Sales: pending_approvals rows in db.TRADING_ENV with action TRIM, EXIT
    or SELL (crew stores result["action"] unchanged), timestamp in
    [--since, --until) (New York dates; default since 2026-12-07, until
    tomorrow). source = "rule" when risk_json has a trim_exit key, else
    "model_flag".
  - Blocked: signals rows with signal SELL_GUARD_SKIPPED in the same window
    and env (agents/crew.py _log_route_exit); source "model_flag" (the guard
    runs only when the verdict carries no trim_exit).
  - Analyst verdicts: signals rows not in db._NON_ANALYST_SIGNALS, in the
    env or with a NULL env and no db.DEGRADED_SIGNAL_PREFIX reasoning, and
    without a decision.route_exit key (the routing copies).
  - Verdict label: decision.final_action, else decision.model_action, else
    signals.signal. Conviction = signals.confidence x 10.
  - Prior: the latest verdict on the ticker at or before the event (looking
    back 30 days). Next: the first verdict after the event within 24 h.
    "none" when there is no such row.
  - Reversed: a model-flag sale (approval or blocked) whose next verdict
    within 24 h is HOLD, ADD or OPEN.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REQUIRED_PORT = "6543"
STATEMENT_TIMEOUT_MS = 60000
NY = ZoneInfo("America/New_York")
DEFAULT_SINCE = "2026-12-07"
SALE_ACTIONS = ("TRIM", "EXIT", "SELL")
GUARD_SIGNAL = "SELL_GUARD_SKIPPED"
NEXT_WINDOW_H = 24
LOOKBACK_DAYS = 30
REVERSAL_LABELS = ("HOLD", "ADD", "OPEN")


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def source_of(risk_json) -> str:
    """"rule" when the approval's risk_json has a trim_exit key."""
    return "rule" if isinstance(risk_json, dict) and "trim_exit" in risk_json else "model_flag"


def verdict_label(final_action, model_action, signal) -> str | None:
    return final_action or model_action or signal or None


def build_verdicts(raw_rows) -> list[dict]:
    """Rows of (id, timestamp, symbol, signal, final_action, model_action,
    confidence) to verdict dicts sorted by (timestamp, id). Pure."""
    out = []
    for sid, ts, sym, sig, final, model, conf in raw_rows:
        out.append({"id": sid, "timestamp": ts, "ticker": sym,
                    "label": verdict_label(final, model, sig),
                    "conviction": None if conf is None else round(float(conf) * 10, 1)})
    out.sort(key=lambda v: (_aware(v["timestamp"]), v["id"]))
    return out


def _hours(a: datetime, b: datetime) -> float:
    return round((_aware(b) - _aware(a)).total_seconds() / 3600.0, 2)


def neighbours(event_ts: datetime, ticker: str, verdicts: list[dict]) -> dict:
    """Trigger (latest at or before event_ts: usually the verdict that made
    the sale), prior (the one before the trigger: what the model said last
    time) and next (first after, within NEXT_WINDOW_H) verdicts on the
    ticker, each None when absent. Pure."""
    t = _aware(event_ts)
    trig = prior = nxt = None
    for v in verdicts:
        if v["ticker"] != ticker:
            continue
        vt = _aware(v["timestamp"])
        if vt <= t:
            prior, trig = trig, v           # sorted ascending: keep the last two
        else:
            if vt - t <= timedelta(hours=NEXT_WINDOW_H):
                nxt = v
            break
    return {
        "trigger": None if trig is None else {
            "label": trig["label"], "conviction": trig["conviction"],
            "hours_before": _hours(trig["timestamp"], t)},
        "prior": None if prior is None else {
            "label": prior["label"], "conviction": prior["conviction"],
            "hours_before": _hours(prior["timestamp"], t)},
        "next": None if nxt is None else {
            "label": nxt["label"], "conviction": nxt["conviction"],
            "hours_after": _hours(t, nxt["timestamp"])},
    }


def build_records(approvals: list[dict], guards: list[dict], verdicts: list[dict]) -> list[dict]:
    """One record per sale approval and per guard-skipped row, time-ordered.
    Approvals: id, ticker, action, conviction, status, timestamp, risk_json.
    Guards: id, ticker, action, conviction, timestamp. Pure."""
    recs = []
    for a in approvals:
        recs.append({"kind": "approval", "id": a["id"], "ticker": a["ticker"],
                     "action": a["action"], "conviction": a["conviction"],
                     "status": a.get("status"), "timestamp": a["timestamp"],
                     "source": source_of(a.get("risk_json"))})
    for g in guards:
        recs.append({"kind": "blocked", "id": g["id"], "ticker": g["ticker"],
                     "action": g.get("action"), "conviction": g.get("conviction"),
                     "status": "BLOCKED", "timestamp": g["timestamp"],
                     "source": "model_flag"})
    for r in recs:
        r.update(neighbours(r["timestamp"], r["ticker"], verdicts))
        nxt = r["next"]
        r["reversed"] = bool(r["source"] == "model_flag" and nxt
                             and (nxt["label"] or "").upper() in REVERSAL_LABELS)
    recs.sort(key=lambda r: (_aware(r["timestamp"]), r["kind"], r["id"]))
    return recs


def summarise(recs: list[dict]) -> dict:
    by = Counter((r["kind"], r["source"]) for r in recs)
    rev = [r for r in recs if r["reversed"]]
    return {
        "approvals_by_source": {s: by.get(("approval", s), 0) for s in ("rule", "model_flag")},
        "blocked_model_flag": by.get(("blocked", "model_flag"), 0),
        "model_flag_total": by.get(("approval", "model_flag"), 0) + by.get(("blocked", "model_flag"), 0),
        "reversed_within_24h": len(rev),
        "reversed_approvals": [r["id"] for r in rev if r["kind"] == "approval"],
        "reversed_blocked": [r["id"] for r in rev if r["kind"] == "blocked"],
        # Approval status at read time (APPROVED / EXPIRED / REJECTED /
        # PENDING; BLOCKED for guard rows). APPROVED is not proof of a fill:
        # a HOLD after an unfilled sale is a plain reversal, after a filled
        # one it may be wording (audit 2026-12-05-1323 #5).
        "reversed_by_status": dict(sorted(Counter(r["status"] or "?" for r in rev).items())),
    }


def _v(v, key) -> str:
    if v is None:
        return "none"
    c = "?" if v["conviction"] is None else f"{v['conviction']:g}"
    h = v.get("hours_before", v.get("hours_after"))
    sign = "-" if "hours_before" in v else "+"
    return f"{v['label']}/{c} {sign}{h:g}h"


def render(recs: list[dict], summary: dict, since: date, until: date, env: str) -> str:
    hdr = ("kind", "id", "ticker", "action", "conv", "status", "time (ET)", "source",
           "trigger verdict", "prior verdict", "next verdict", "rev")
    rows = []
    for r in recs:
        ts = _aware(r["timestamp"]).astimezone(NY).strftime("%m-%d %H:%M")
        conv = "?" if r["conviction"] is None else f"{r['conviction']:g}"
        rows.append((r["kind"], str(r["id"]), r["ticker"] or "?", r["action"] or "?", conv,
                     r["status"] or "?", ts, r["source"], _v(r["trigger"], "trigger"),
                     _v(r["prior"], "prior"),
                     _v(r["next"], "next"), "yes" if r["reversed"] else ""))
    widths = [max(len(h), *(len(x[i]) for x in rows)) if rows else len(h)
              for i, h in enumerate(hdr)]
    fmt = lambda row: "  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip()
    lines = [f"Model-flag sale review, env {env}, [{since}, {until}) New York dates",
             "Engineering readout; counts and labels only.", "", fmt(hdr)]
    lines += [fmt(r) for r in rows] or ["(no rows)"]
    s = summary
    lines += ["", "Summary",
              f"  approvals: rule {s['approvals_by_source']['rule']}, "
              f"model_flag {s['approvals_by_source']['model_flag']}",
              f"  sales blocked by the guard (SELL_GUARD_SKIPPED): {s['blocked_model_flag']}",
              f"  model-flag sales (approved + blocked) {s['model_flag_total']}; next verdict within "
              f"{NEXT_WINDOW_H} h was {'/'.join(REVERSAL_LABELS)}: {s['reversed_within_24h']} "
              f"(approvals {s['reversed_approvals'] or 'none'}, blocked {s['reversed_blocked'] or 'none'})",
              f"  reversals by approval status (APPROVED is not proof of a fill): "
              f"{', '.join(f'{k} {v}' for k, v in s['reversed_by_status'].items()) or 'none'}"]
    return "\n".join(lines) + "\n"


_APPROVALS_SQL = """
SELECT id, timestamp, ticker, action, conviction, status, risk_json
FROM pending_approvals
WHERE trading_env = %(env)s AND action IN %(actions)s
  AND timestamp >= %(start)s AND timestamp < %(end)s
ORDER BY timestamp, id
"""

_GUARDS_SQL = """
SELECT id, timestamp, symbol, COALESCE(decision->>'final_action', decision->>'model_action'),
       confidence
FROM signals
WHERE trading_env = %(env)s AND signal = %(guard)s
  AND timestamp >= %(start)s AND timestamp < %(end)s
ORDER BY timestamp, id
"""

_VERDICTS_SQL = """
SELECT id, timestamp, symbol, signal, decision->>'final_action', decision->>'model_action',
       confidence
FROM signals
WHERE symbol = ANY(%(tickers)s) AND timestamp >= %(vstart)s AND timestamp < %(vend)s
  AND signal NOT IN %(non_analyst)s AND signal <> 'SCREENED_IN'
  AND (trading_env = %(env)s
       OR (trading_env IS NULL AND COALESCE(reasoning, '') NOT LIKE %(degraded)s))
  AND NOT (COALESCE(decision, '{}'::jsonb) ? %(copy_key)s)
ORDER BY timestamp, id
"""


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--since", default=DEFAULT_SINCE, help="YYYY-MM-DD, New York date")
    ap.add_argument("--until", help="YYYY-MM-DD, New York date, exclusive; default tomorrow")
    ap.add_argument("--json", action="store_true", help="machine output instead of the table")
    args = ap.parse_args(argv)
    now = datetime.now(timezone.utc)
    if os.getenv("SUPABASE_PORT", "") != REQUIRED_PORT:
        print(f"SUPABASE_PORT must be {REQUIRED_PORT} (the transaction pooler); not reading.",
              file=sys.stderr)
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

    cwd = os.getcwd()
    sys.path.insert(0, cwd if os.path.isfile(os.path.join(cwd, "db.py")) else ROOT)
    import db
    if not os.getenv("SUPABASE_HOST"):
        print("No SUPABASE_HOST after importing db (no .env beside it?); run with "
              "env -C ~/Desktop/trading_bot. Not connecting.", file=sys.stderr)
        return 2
    env = db.TRADING_ENV
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = %s", (STATEMENT_TIMEOUT_MS,))
            cur.execute(_APPROVALS_SQL, {"env": env, "actions": SALE_ACTIONS,
                                         "start": start, "end": end})
            approvals = [dict(zip(("id", "timestamp", "ticker", "action", "conviction",
                                   "status", "risk_json"), r)) for r in cur.fetchall()]
            cur.execute(_GUARDS_SQL, {"env": env, "guard": GUARD_SIGNAL,
                                      "start": start, "end": end})
            guards = [{"id": i, "timestamp": t, "ticker": s, "action": a,
                       "conviction": None if c is None else round(float(c) * 10, 1)}
                      for i, t, s, a, c in cur.fetchall()]
            tickers = sorted({x["ticker"] for x in approvals + guards if x["ticker"]})
            raw = []
            if tickers:
                cur.execute(_VERDICTS_SQL, {
                    "tickers": tickers, "vstart": start - timedelta(days=LOOKBACK_DAYS),
                    "vend": end + timedelta(hours=NEXT_WINDOW_H), "non_analyst": tuple(db._NON_ANALYST_SIGNALS),
                    "env": env, "degraded": db.DEGRADED_SIGNAL_PREFIX + "%",
                    "copy_key": db._VERDICT_COPY_KEY})
                raw = cur.fetchall()
    finally:
        try:
            conn.rollback()
        finally:
            db._put_conn(conn)
    recs = build_records(approvals, guards, build_verdicts(raw))
    summary = summarise(recs)
    if args.json:
        print(json.dumps({"env": env, "since": since.isoformat(), "until": until.isoformat(),
                          "records": recs, "summary": summary}, indent=1, default=str))
    else:
        print(render(recs, summary, since, until, env), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
