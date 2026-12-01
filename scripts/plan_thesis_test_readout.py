"""Plan thesis-test readout (audit 2026-11-27 20:53 #1(a) and #3, roadmap 04g4).

Every verdict's model output carries a test for its own thesis
(expectation_gap.upside_exists_if) and the catalyst's stated outcomes
(catalyst.expected_upside_if_positive / expected_downside_if_negative).
plan_from_verdict keeps neither on the plan row. This readout joins each
trade_plans row to the verdict that created it and lists those fields
beside the plan's catalyst date, so a passed catalyst can be read against
what the model said would happen.

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \
        ~/trading_bot/scripts/plan_thesis_test_readout.py [--since 2026-11-01] [--out FILE]

The creating verdict is the one whose provenance.plan names the plan:
relation NEW_PLAN or SEEDED with plan_id = the plan, or REVISE with
new_plan_id = the plan. Text fields are shown as written, cut to 200
characters, with dollar amounts masked. The section on "scenarios" counts
model outputs carrying a scenarios key, split by whether the scenarios
add-on was requested (provenance.analyst_addons.scenarios_requested): the
base prompt's field order names scenarios, but its schema has none.

Audit 2026-12-01 08:53 #2 adds two columns for passed plans: own_earnings
(the catalyst date equals an earnings date stored for that ticker, in
earnings_calendar or earnings_calendar_history) and the count of each exact
(if positive, if negative) range pair, so a range used for most plans shows.

Counts and text only: no prices, sizes or account values. Whether and how
the thesis test is scored is a research choice (Luke). Read-only: one
transaction opened READ ONLY with a statement timeout. Refuses to run
unless SUPABASE_PORT is 6543.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from datetime import date, datetime, time
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REQUIRED_PORT = "6543"
STATEMENT_TIMEOUT_MS = 60000
NY = ZoneInfo("America/New_York")
TEXT_MAX = 200
_DOLLARS = re.compile(r"\$\s?\d[\d,]*(\.\d+)?")

_PLANS_SQL = """
SELECT id, ticker, source, revision, created_at, catalyst_date
FROM trade_plans
WHERE created_at >= %(start)s AND (trading_env = %(env)s OR trading_env IS NULL)
ORDER BY created_at, id
"""

_CREATORS_SQL = """
SELECT CASE WHEN s.provenance->'plan'->>'relation' = 'REVISE'
            THEN s.provenance->'plan'->>'new_plan_id'
            ELSE s.provenance->'plan'->>'plan_id' END,
       s.provenance->'plan'->>'relation',
       s.decision->'model_output'->'expectation_gap'->>'upside_exists_if',
       s.decision->'model_output'->'catalyst'->>'expected_upside_if_positive',
       s.decision->'model_output'->'catalyst'->>'expected_downside_if_negative'
FROM signals s
WHERE s.timestamp >= %(start)s AND (s.trading_env = %(env)s OR s.trading_env IS NULL)
  AND s.provenance->'plan'->>'relation' IN ('NEW_PLAN', 'SEEDED', 'REVISE')
"""

_EARNINGS_SQL = """
SELECT ticker, earnings_date FROM earnings_calendar WHERE ticker = ANY(%(tickers)s)
UNION
SELECT ticker, earnings_date FROM earnings_calendar_history WHERE ticker = ANY(%(tickers)s)
"""

_SCENARIOS_SQL = """
SELECT COALESCE(s.provenance->'analyst_addons'->>'scenarios_requested', 'absent'),
       COUNT(*), COUNT(*) FILTER (WHERE s.decision->'model_output' ? 'scenarios')
FROM signals s
WHERE s.timestamp >= %(start)s AND (s.trading_env = %(env)s OR s.trading_env IS NULL)
  AND s.decision ? 'model_output'
GROUP BY 1 ORDER BY 1
"""


def db_root(cwd: str | None = None) -> str:
    """The directory db is imported from: cwd when it holds a db.py, else
    this script's checkout."""
    cwd = os.getcwd() if cwd is None else cwd
    return cwd if os.path.isfile(os.path.join(cwd, "db.py")) else ROOT


def clean(text) -> str:
    """One line, dollar amounts masked, cut to TEXT_MAX; '-' when empty."""
    if text is None:
        return "-"
    s = " ".join(str(text).split())
    s = _DOLLARS.sub("$[x]", s).replace("|", "/")
    if not s:
        return "-"
    return s if len(s) <= TEXT_MAX else s[:TEXT_MAX - 1] + "…"


def build(plans: list[dict], creators: list[tuple], today: date,
          earnings: set | None = None) -> list[dict]:
    """One record per plan: its creating verdict's fields (the first creator
    row per plan id), whether its catalyst date has passed, and whether that
    date is one of the ticker's stored earnings dates (None without them)."""
    by_id: dict[str, tuple] = {}
    for row in creators:
        pid = row[0]
        if pid is not None and str(pid) not in by_id:
            by_id[str(pid)] = row
    out = []
    for p in plans:
        c = by_id.get(str(p["id"]))
        cd = p.get("catalyst_date")
        out.append({
            "plan_id": p["id"], "ticker": p["ticker"], "source": p.get("source"),
            "revision": p.get("revision"), "catalyst_date": cd.isoformat() if cd else None,
            "catalyst_passed": bool(cd and cd < today),
            "own_earnings": (None if earnings is None or not cd
                             else (p["ticker"], cd) in earnings),
            "creator": c[1] if c else None,
            "upside_exists_if": c[2] if c else None,
            "upside_if_positive": c[3] if c else None,
            "downside_if_negative": c[4] if c else None,
        })
    return out


def render(records: list[dict], scenarios: list[tuple], since: date, env: str,
           head: str, now: datetime) -> str:
    n = len(records)
    linked = [r for r in records if r["creator"]]
    has_test = [r for r in linked if r["upside_exists_if"]]
    passed = [r for r in records if r["catalyst_passed"]]
    own = sum(1 for r in passed if r.get("own_earnings"))
    pairs: dict[tuple, int] = {}
    for r in passed:
        k = (clean(r["upside_if_positive"]), clean(r["downside_if_negative"]))
        pairs[k] = pairs.get(k, 0) + 1
    lines = [f"# Plan thesis-test readout ({env}, plans since {since})", "",
             f"Generated {now.astimezone(NY):%Y-%m-%d %H:%M} ET at {head}. "
             "Text as the model wrote it (dollar amounts masked); not scored. Whether "
             "and how the thesis test is scored is a research choice (Luke).", "",
             f"- Plans: {n}; with their creating verdict found: {len(linked)}; "
             f"of those with a thesis test (upside_exists_if): {len(has_test)}",
             f"- Plans whose catalyst date has passed: {len(passed)}; of those dated to the "
             f"ticker's own stored earnings date: {own}", "",
             "## Plans whose catalyst date has passed", ""]
    if not passed:
        lines.append("None.")
    else:
        lines += ["| plan | ticker | catalyst date | own earnings | created by | thesis test | "
                  "if positive | if negative |", "|---|---|---|---|---|---|---|---|"]
        for r in passed:
            oe = {True: "yes", False: "no", None: "-"}[r.get("own_earnings")]
            lines.append(f"| {r['plan_id']} | {r['ticker']} | {r['catalyst_date']} | {oe} | "
                         f"{r['creator'] or 'not found'} | {clean(r['upside_exists_if'])} | "
                         f"{clean(r['upside_if_positive'])} | {clean(r['downside_if_negative'])} |")
    lines += ["", "## Stated range pairs (plans whose catalyst date has passed)", ""]
    if pairs:
        lines += ["| if positive | if negative | plans |", "|---|---|---|"]
        lines += [f"| {a} | {b} | {n} |" for (a, b), n in
                  sorted(pairs.items(), key=lambda kv: (-kv[1], kv[0]))]
    else:
        lines.append("None.")
    lines += ["", "## Model outputs carrying a scenarios key", "",
              "The base prompt's field order names scenarios; only the add-on defines the field.",
              "", "| scenarios_requested | verdicts | with a scenarios key |", "|---|---|---|"]
    lines += [f"| {req} | {total} | {with_key} |" for req, total, with_key in scenarios]
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="2026-11-01", help="YYYY-MM-DD, New York date")
    ap.add_argument("--env", default="live")
    ap.add_argument("--out", help="write the markdown here instead of stdout")
    args = ap.parse_args(argv)
    if os.getenv("SUPABASE_PORT", "") != REQUIRED_PORT:
        print(f"SUPABASE_PORT must be {REQUIRED_PORT} (the transaction pooler); not reading.",
              file=sys.stderr)
        return 2
    since = date.fromisoformat(args.since)
    start = datetime.combine(since, time(0), tzinfo=NY)
    sys.path.insert(0, db_root())
    import db
    if not os.getenv("SUPABASE_HOST"):
        print("No SUPABASE_HOST after importing db; run with env -C ~/Desktop/trading_bot. "
              "Not connecting.", file=sys.stderr)
        return 2
    params = {"env": args.env, "start": start}
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = %s", (STATEMENT_TIMEOUT_MS,))
            cur.execute(_PLANS_SQL, params)
            cols = ("id", "ticker", "source", "revision", "created_at", "catalyst_date")
            plans = [dict(zip(cols, r)) for r in cur.fetchall()]
            cur.execute(_CREATORS_SQL, params)
            creators = cur.fetchall()
            cur.execute(_SCENARIOS_SQL, params)
            scenarios = cur.fetchall()
            cur.execute(_EARNINGS_SQL, {"tickers": sorted({p["ticker"] for p in plans})})
            earnings = {(t, d) for t, d in cur.fetchall()}
        conn.rollback()
    finally:
        db._put_conn(conn)
    head = subprocess.run(["git", "-C", ROOT, "rev-parse", "--short", "HEAD"],
                          capture_output=True, text=True).stdout.strip() or "unknown"
    now = datetime.now(NY)
    text = render(build(plans, creators, now.date(), earnings), scenarios, since, args.env, head, now)
    if args.out:
        with open(args.out, "w") as f:
            f.write(text)
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
