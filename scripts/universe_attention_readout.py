"""Universe attention readout: each watchlist name's screens, relevant
screens, analyst verdicts and routed approvals over the last N weeks, and how
often each candidate-scan name recurs.

Read-only engineering readout (pilot phase; limitations audit 2026-12-06
09:23 #4). The watchlist has not changed since 10-28, and the weekly
candidate scan's 25 names are never acted on by design. This lists where the
pipeline's attention goes and which candidates keep coming back. It applies
no rule and no threshold: adding, removing or demoting a name is the
owner's decision. Counts and labels only.

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \
        scripts/universe_attention_readout.py [--weeks 8] [--json]

Definitions:
  - Watchlist names: every ticker in a knowledge/watchlist.md table row,
    rows knowledge_loader can't parse included (INTC, NLST).
  - Screens: signals rows SCREENED_IN or SCREENED_OUT in db.TRADING_ENV;
    relevant = SCREENED_IN.
  - Verdicts: signals rows not in db._NON_ANALYST_SIGNALS and not
    SCREENED_IN, in the env or with a NULL env and no
    db.DEGRADED_SIGNAL_PREFIX reasoning, without a decision.route_exit key
    (the routing copies).
  - Routed: pending_approvals rows in the env, is_test not true.
  - Off-list: names with any of the counts above that are not on the
    watchlist.
  - Candidates: watchlist_candidates rows in the window; scans = distinct
    New York dates of scanned_at; per ticker, the number of scans it was
    scored in (every name with movement >= 15 gets a row, not only the
    returned shortlist; audit 2026-12-07 13:23 #2), its last scan date and
    whether it is on the watchlist. The shortlist itself is on the
    candidate_scan_funnel activity row (returned_tickers) from 12-14 (Monday scans).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REQUIRED_PORT = "6543"
STATEMENT_TIMEOUT_MS = 60000
NY = ZoneInfo("America/New_York")
DEFAULT_WEEKS = 8
_ROW = re.compile(r"^\|\s*([A-Z][A-Z0-9.\-]{0,9})\s*\|")
_COUNTS = ("screens", "relevant", "verdicts", "routed")
CANDIDATES_SHOWN = 30
# signals has SCREENED_OUT rows from 2026-10-28 and SCREENED_IN rows from
# 2026-11-05 05:05 ET (audit-method-notes): a window starting earlier
# undercounts screens and relevant screens.
SCREEN_COVERAGE_FROM = datetime(2026, 11, 5, 5, 5, tzinfo=NY)


def watchlist_tickers(text: str) -> list[str]:
    """Tickers in the first column of markdown table rows, in file order,
    deduped; the header row ("Ticker") is skipped. Pure."""
    seen = []
    for line in text.splitlines():
        m = _ROW.match(line.strip())
        if m and m.group(1) not in ("TICKER",) and m.group(1) not in seen:
            seen.append(m.group(1))
    return seen


def build(watchlist: list[str], counts: dict, candidates: list[tuple]) -> dict:
    """counts: {kind: {ticker: n}} for kind in _COUNTS. candidates:
    (ticker, scan_date) pairs. Pure."""
    names = {}
    for t in watchlist:
        names[t] = {k: int(counts.get(k, {}).get(t, 0)) for k in _COUNTS}
    off = sorted({t for k in _COUNTS for t in counts.get(k, {}) if t not in names})
    off_list = {t: {k: int(counts.get(k, {}).get(t, 0)) for k in _COUNTS} for t in off}
    scans = sorted({d for _, d in candidates})
    rec = defaultdict(set)
    for t, d in candidates:
        rec[t].add(d)
    cand = sorted(({"ticker": t, "scans": len(ds), "last": max(ds).isoformat(),
                    "on_watchlist": t in names} for t, ds in rec.items()),
                  key=lambda c: (-c["scans"], c["ticker"]))
    total_v = sum(v["verdicts"] for v in names.values())
    return {"names": names, "off_list": off_list, "n_scans": len(scans),
            "candidates": cand,
            "summary": {"watchlist": len(names),
                        "no_screen": sum(1 for v in names.values() if not v["screens"]),
                        "no_verdict": sum(1 for v in names.values() if not v["verdicts"]),
                        "verdicts": total_v,
                        "top_share": (round(max(v["verdicts"] for v in names.values()) / total_v, 3)
                                      if names and total_v else None)}}


def render(r: dict, weeks: int, env: str, now: datetime | None = None) -> str:
    s = r["summary"]
    start = (now or datetime.now(timezone.utc)) - timedelta(weeks=weeks)
    lines = [f"Universe attention readout, env {env}, last {weeks} weeks",
             "Engineering readout; counts only. Universe changes are the owner's decision.", "",
             f"Watchlist names {s['watchlist']}: no screen {s['no_screen']}, no verdict "
             f"{s['no_verdict']}; verdicts {s['verdicts']}, largest single-name share "
             f"{s['top_share'] if s['top_share'] is not None else 'n/a'}"]
    if start < SCREEN_COVERAGE_FROM:
        lines.append("Coverage: screen rows exist only from 10-28 (screened out) and 11-05 05:05 ET "
                     "(screened in); screens and relevant undercount the weeks before.")
    lines.append("")
    hdr = ("ticker",) + _COUNTS
    rows = sorted(r["names"].items(), key=lambda kv: (-kv[1]["verdicts"], -kv[1]["screens"], kv[0]))
    table = [(t,) + tuple(str(v[k]) for k in _COUNTS) for t, v in rows]
    widths = [max(len(h), *(len(x[i]) for x in table)) if table else len(h)
              for i, h in enumerate(hdr)]
    fmt = lambda row: "  ".join(c.ljust(w) for c, w in zip(row, widths)).rstrip()
    lines += [fmt(hdr)] + ([fmt(x) for x in table] or ["(no watchlist names)"])
    if r["off_list"]:
        lines += ["", "Off-list names with activity: " + ", ".join(
            f"{t} ({'/'.join(str(v[k]) for k in _COUNTS)})" for t, v in r["off_list"].items())]
    lines += ["", f"Candidate scan: {r['n_scans']} scans in the window; names scored "
                  f"(movement >= 15; not only the returned shortlist), by scans scored in"]
    if r["candidates"]:
        shown = r["candidates"][:CANDIDATES_SHOWN]
        lines += ["  " + ", ".join(f"{c['ticker']} {c['scans']}/{r['n_scans']}"
                                   + (" (on list)" if c["on_watchlist"] else "")
                                   for c in shown)]
        rest = r["candidates"][CANDIDATES_SHOWN:]
        if rest:
            lines += [f"  ... and {len(rest)} more, each scored in {rest[0]['scans']} "
                      f"scans or fewer (--json lists all)"]
    else:
        lines += ["  (no candidates)"]
    return "\n".join(lines) + "\n"


_SCREENS_SQL = """
SELECT symbol, signal, count(*) FROM signals
WHERE trading_env = %(env)s AND signal IN ('SCREENED_IN', 'SCREENED_OUT')
  AND timestamp >= %(start)s
GROUP BY symbol, signal
"""

_VERDICTS_SQL = """
SELECT symbol, count(*) FROM signals
WHERE timestamp >= %(start)s
  AND signal NOT IN %(non_analyst)s AND signal <> 'SCREENED_IN'
  AND (trading_env = %(env)s
       OR (trading_env IS NULL AND COALESCE(reasoning, '') NOT LIKE %(degraded)s))
  AND NOT (COALESCE(decision, '{}'::jsonb) ? %(copy_key)s)
GROUP BY symbol
"""

_ROUTED_SQL = """
SELECT ticker, count(*) FROM pending_approvals
WHERE trading_env = %(env)s AND COALESCE(is_test, false) = false AND timestamp >= %(start)s
GROUP BY ticker
"""

_CANDIDATES_SQL = """
SELECT ticker, (scanned_at AT TIME ZONE 'America/New_York')::date
FROM watchlist_candidates WHERE scanned_at >= %(start)s
"""


def _fetch(weeks: int, env: str) -> tuple[dict, list]:
    """({kind: {ticker: n}}, [(ticker, scan_date)]) for the last `weeks`
    weeks, read-only. db must be importable (main puts the deployed clone on
    sys.path; weekly_readouts runs inside it)."""
    import db
    start = datetime.now(timezone.utc) - timedelta(weeks=weeks)
    counts = {k: {} for k in _COUNTS}
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = %s", (STATEMENT_TIMEOUT_MS,))
            cur.execute(_SCREENS_SQL, {"env": env, "start": start})
            for sym, sig, n in cur.fetchall():
                counts["screens"][sym] = counts["screens"].get(sym, 0) + n
                if sig == "SCREENED_IN":
                    counts["relevant"][sym] = n
            cur.execute(_VERDICTS_SQL, {"start": start, "env": env,
                                        "non_analyst": tuple(db._NON_ANALYST_SIGNALS),
                                        "degraded": db.DEGRADED_SIGNAL_PREFIX + "%",
                                        "copy_key": db._VERDICT_COPY_KEY})
            counts["verdicts"] = dict(cur.fetchall())
            cur.execute(_ROUTED_SQL, {"env": env, "start": start})
            counts["routed"] = dict(cur.fetchall())
            cur.execute(_CANDIDATES_SQL, {"start": start})
            candidates = [(t, d) for t, d in cur.fetchall() if t and d]
    finally:
        try:
            conn.rollback()
        finally:
            db._put_conn(conn)
    return counts, candidates


def read_watchlist(root: str = ROOT) -> list[str]:
    with open(os.path.join(root, "knowledge", "watchlist.md"), encoding="utf-8") as f:
        return watchlist_tickers(f.read())


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--weeks", type=int, default=DEFAULT_WEEKS)
    ap.add_argument("--json", action="store_true", help="machine output instead of the table")
    args = ap.parse_args(argv)
    if os.getenv("SUPABASE_PORT", "") != REQUIRED_PORT:
        print(f"SUPABASE_PORT must be {REQUIRED_PORT} (the transaction pooler); not reading.",
              file=sys.stderr)
        return 2
    if args.weeks < 1:
        print("--weeks must be at least 1.", file=sys.stderr)
        return 2
    cwd = os.getcwd()
    base = cwd if os.path.isfile(os.path.join(cwd, "db.py")) else ROOT
    sys.path.insert(0, base)
    import db
    if not os.getenv("SUPABASE_HOST"):
        print("No SUPABASE_HOST after importing db (no .env beside it?); run with "
              "env -C ~/Desktop/trading_bot. Not connecting.", file=sys.stderr)
        return 2
    env = db.TRADING_ENV
    r = build(read_watchlist(base), *_fetch(args.weeks, env))
    if args.json:
        print(json.dumps({"env": env, "weeks": args.weeks, **r}, indent=1, default=str))
    else:
        print(render(r, args.weeks, env), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
