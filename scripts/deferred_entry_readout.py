"""Deferred-entry readout: each OPEN / ADD approval, whether it was decided in
session or outside it, and how it ended.

Read-only engineering readout (pilot phase; limitations audit 2026-12-06
11:23 #1). A buy approved outside market hours waits for the open
(execution.execute_approved's market-hours gate, tasks.retry_deferred_entry)
and can then be given up on a stale price, superseded by a later verdict or
expired by the deferred-entry age rule. From 11-02 to 12-04 none of the 7
deferred buys executed, while all 7 approved in session did. This readout
keeps that tally current. It applies no rule and no threshold. Labels, ids
and minutes only: no price, share count, dollar value or account id is
printed.

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \
        scripts/deferred_entry_readout.py [--since 2026-11-02] [--json]

Definitions:
  - Approvals: pending_approvals rows in db.TRADING_ENV with action OPEN or
    ADD, is_test not true, timestamp at or after --since (New York date).
  - Session: "in_session" when the approval's New York time is Mon-Fri
    09:30-16:00, else "outside". Exchange holidays and early closes count as
    in session (known limit).
  - Outcome, from the stored status and status_reason (execution's
    _outcome texts):
      executed         status APPROVED (not proof of a fill)
      in_flight        FAILED, reason "deferred: ..." (a re-check chain still
                       running, or one whose retry never ran)
      stale_price      FAILED, "price still stale" or another stale reason
      gap_fading       FAILED, "opening gap fading"
      gap_unconfirmed  FAILED, "gap unconfirmed" or "gap check could not run"
      drift            FAILED, "price drifted since sizing"
      skipped_other    FAILED, any other "skipped: ..." (buy room, halt, ...)
      superseded       EXPIRED with "superseded" in the reason
      age_expired      EXPIRED with "old" in the reason (deferred-entry age rule)
      pending          PENDING
      other            anything else, shown as other:<status>
  - Yahoo fallback: per approval, the quote_fallback_used activity rows
    (tries, accepted), "-" when there are none.
  - Minutes to outcome: decided_at minus timestamp, when decided_at is set.
"""
from __future__ import annotations

import argparse
import json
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
ENTRY_ACTIONS = ("OPEN", "ADD")
OUTCOMES = ("executed", "in_flight", "stale_price", "gap_fading", "gap_unconfirmed", "drift",
            "skipped_other", "superseded", "age_expired", "pending")
_RTH_OPEN, _RTH_CLOSE = time(9, 30), time(16, 0)


def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)


def session_of(ts: datetime) -> str:
    et = _aware(ts).astimezone(NY)
    return ("in_session" if et.weekday() < 5 and _RTH_OPEN <= et.time() < _RTH_CLOSE
            else "outside")


def outcome_of(status, reason) -> str:
    s, r = str(status or "").upper(), str(reason or "").lower()
    if s == "APPROVED":
        return "executed"
    if s == "FAILED":
        if r.startswith("deferred:"):
            return "in_flight"
        if "gap fading" in r:
            return "gap_fading"
        if "gap unconfirmed" in r or "gap check could not run" in r:
            return "gap_unconfirmed"
        if "drifted" in r:
            return "drift"
        if "stale" in r:
            return "stale_price"
        if r.startswith("skipped:"):
            return "skipped_other"
    if s == "EXPIRED" and "superseded" in r:
        return "superseded"
    if s == "EXPIRED" and "old" in r:
        return "age_expired"
    if s == "PENDING":
        return "pending"
    return f"other:{s or '?'}"


def build_records(rows: list[dict], fallback: dict | None = None) -> list[dict]:
    """rows: id, timestamp, ticker, action, conviction, status,
    status_reason, decided_at. fallback: {approval_id: (tries, accepted)}
    from quote_fallback_used rows. Pure."""
    fallback = fallback or {}
    recs = []
    for r in rows:
        ts, dec = r["timestamp"], r.get("decided_at")
        mins = (round((_aware(dec) - _aware(ts)).total_seconds() / 60, 1)
                if ts is not None and dec is not None else None)
        recs.append({"id": r["id"], "ticker": r.get("ticker"), "action": r.get("action"),
                     "conviction": r.get("conviction"), "timestamp": ts,
                     "session": session_of(ts), "status": r.get("status"),
                     "outcome": outcome_of(r.get("status"), r.get("status_reason")),
                     "minutes_to_outcome": mins,
                     "yf_fallback": fallback.get(r["id"])})
    recs.sort(key=lambda x: (_aware(x["timestamp"]), x["id"]))
    return recs


def summarise(recs: list[dict]) -> dict:
    by = Counter((r["session"], r["outcome"]) for r in recs)
    out = {}
    for sess in ("in_session", "outside"):
        n = sum(v for (s, _), v in by.items() if s == sess)
        out[sess] = {"n": n, **{o: by.get((sess, o), 0) for o in OUTCOMES},
                     "other": sum(v for (s, o), v in by.items()
                                  if s == sess and o.startswith("other:"))}
    return out


def render(recs: list[dict], summary: dict, since: date, env: str) -> str:
    hdr = ("id", "ticker", "action", "conv", "time (ET)", "session", "outcome", "min to outcome",
           "yahoo tries/accepted")
    rows = []
    for r in recs:
        ts = _aware(r["timestamp"]).astimezone(NY).strftime("%m-%d %a %H:%M")
        conv = "?" if r["conviction"] is None else f"{r['conviction']:g}"
        mins = "?" if r["minutes_to_outcome"] is None else f"{r['minutes_to_outcome']:g}"
        yf = r.get("yf_fallback")
        rows.append((str(r["id"]), r["ticker"] or "?", r["action"] or "?", conv, ts,
                     r["session"], r["outcome"], mins, f"{yf[0]}/{yf[1]}" if yf else "-"))
    widths = [max(len(h), *(len(x[i]) for x in rows)) if rows else len(h)
              for i, h in enumerate(hdr)]
    fmt = lambda row: "  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip()
    lines = [f"Deferred-entry readout, env {env}, approvals since {since} (New York dates)",
             "Engineering readout; counts and labels only. executed = status APPROVED, "
             "not proof of a fill.", "", fmt(hdr)]
    lines += [fmt(r) for r in rows] or ["(no rows)"]
    lines += ["", "Summary (session: n; " + ", ".join(OUTCOMES) + ", other)"]
    for sess in ("in_session", "outside"):
        s = summary[sess]
        lines.append(f"  {sess}: {s['n']}; " + ", ".join(f"{o} {s[o]}" for o in OUTCOMES)
                     + f", other {s['other']}")
    return "\n".join(lines) + "\n"


_SQL = """
SELECT id, timestamp, ticker, action, conviction, status, status_reason, decided_at
FROM pending_approvals
WHERE trading_env = %(env)s AND action IN %(actions)s
  AND COALESCE(is_test, false) = false
  AND timestamp >= %(start)s
ORDER BY timestamp, id
"""

_FALLBACK_SQL = """
SELECT (extra_json->>'approval_id')::int, count(*),
       count(*) FILTER (WHERE extra_json->>'accepted' = 'true')
FROM activity_feed
WHERE stage = 'quote_fallback_used' AND ts >= %(start)s
  AND extra_json->>'approval_id' ~ '^[0-9]+$'
GROUP BY 1
"""


def _fetch(since: date, env: str) -> tuple[list[dict], dict]:
    """(OPEN/ADD approvals since `since`, {approval_id: (fallback tries,
    accepted)}), read-only. db must be importable
    (main puts the deployed clone on sys.path; weekly_readouts runs inside
    it)."""
    import db
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = %s", (STATEMENT_TIMEOUT_MS,))
            cur.execute(_SQL, {"env": env, "actions": ENTRY_ACTIONS,
                               "start": datetime.combine(since, time(0), tzinfo=NY)})
            cols = ("id", "timestamp", "ticker", "action", "conviction", "status",
                    "status_reason", "decided_at")
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            cur.execute(_FALLBACK_SQL, {"start": datetime.combine(since, time(0), tzinfo=NY)})
            fallback = {a: (int(n), int(k)) for a, n, k in cur.fetchall()}
    finally:
        try:
            conn.rollback()
        finally:
            db._put_conn(conn)
    return rows, fallback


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
    recs = build_records(*_fetch(since, env))
    summary = summarise(recs)
    if args.json:
        print(json.dumps({"env": env, "since": since.isoformat(), "records": recs,
                          "summary": summary}, indent=1, default=str))
    else:
        print(render(recs, summary, since, env), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
