"""Stale-catalyst streak readout (roadmap 04eh): for each held position (a
position_stops row in the env), its current run of consecutive stale-catalyst
verdicts and the history of those runs since entry. Engineering readout,
record only; no thresholds. A time stop or a brief line is Luke's.

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \\
        scripts/stale_catalyst_readout.py [--ticker IONQ] [--env live]

Each 72B verdict row since the position's opened_at gets a flag: its own
decision.stale_catalyst_streak.catalyst_stale when the row has the record
("recorded"), else agents/stale_catalyst.derive_flag on the row (the live
rule re-run on the stored reply, the sizing bucket and the row time:
"derived"; None when it can't be told). Then:
  current streak: the run ending at the newest verdict (0 when it isn't
    flagged): verdicts, ET sessions, the first flag, what ended the run;
  runs: each run of consecutive flagged verdicts (start, end, verdicts,
    sessions); an unknown flag ends a run;
  per ET day: verdicts, flagged, unknown;
  recent share: flagged and unknown among the last RECENT_N verdicts. The
    streak stops at the first unflagged verdict, and whether a roll is
    flagged depends on whether its reply wrote a catalyst date, so a name
    flagged on most rolls can still show short runs (audit 2026-12-03
    09:23 #1, roadmap 04go); the share shows that.
One READ ONLY transaction with a statement timeout, rolled back. Refuses to
run unless SUPABASE_PORT is 6543 (the transaction pooler).
"""
from __future__ import annotations

import argparse
import os
import sys
from collections import defaultdict
from datetime import datetime

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from agents import stale_catalyst as sc      # noqa: E402

READ_PORT = 6543
STATEMENT_TIMEOUT_MS = 30000
RECENT_N = 10


def position_summary(rows: list[dict]) -> dict:
    """rows: one position's verdict rows, oldest first (the keys
    stale_catalyst._read gives). Pure."""
    flags = [(r, *sc.row_flag(r)) for r in rows]
    out = {"verdicts": len(rows), "flagged": sum(f is True for _, f, _ in flags),
           "unknown": sum(f is None for _, f, _ in flags),
           "derived": sum(b == "derived" for _, _, b in flags), "current": None,
           "runs": [], "days": {}}
    recent = flags[-RECENT_N:]
    out["recent"] = {"verdicts": len(recent), "flagged": sum(f is True for _, f, _ in recent),
                     "unknown": sum(f is None for _, f, _ in recent)}
    if rows:
        newest, f, _ = flags[-1]
        out["current"] = sc.streak(f, newest["ts"], [r for r, _, _ in reversed(flags[:-1])])
    run: list = []
    for r, f, _ in flags + [(None, False, None)]:
        if f is True:
            run.append(r["ts"])
            continue
        if run:
            out["runs"].append({"start": run[0], "end": run[-1], "verdicts": len(run),
                                "sessions": len({sc._session(t) for t in run})})
            run = []
    days: dict = defaultdict(lambda: {"verdicts": 0, "flagged": 0, "unknown": 0})
    for r, f, _ in flags:
        d = days[sc._session(r["ts"])]
        d["verdicts"] += 1
        d["flagged"] += f is True
        d["unknown"] += f is None
    out["days"] = dict(days)
    return out


def _t(ts) -> str:
    return ts.astimezone(sc.NY).strftime("%Y-%m-%d %H:%M") if ts is not None else "-"


def render(positions: dict) -> str:
    """positions: {ticker: {"entry_at", "summary"}}. Markdown tables."""
    out = ["| ticker | entry (ET) | verdicts | flagged | unknown | derived | current streak "
           "(verdicts / sessions) | first flag (ET) | run ended by |",
           "|---|---|---|---|---|---|---|---|---|"]
    for t in sorted(positions):
        p = positions[t]
        s = p["summary"]
        c = s["current"] or {}
        first = c.get("first_flag_at")
        out.append(f"| {t} | {_t(p['entry_at'])} | {s['verdicts']} | {s['flagged']} | {s['unknown']} "
                   f"| {s['derived']} | {c.get('verdicts', 0)} / {c.get('sessions', 0)} "
                   f"| {_t(datetime.fromisoformat(first)) if first else '-'} "
                   f"| {c.get('stopped_by') or '-'} |")
    out += ["", "### Runs of consecutive stale-catalyst verdicts", "",
            "| ticker | start (ET) | end (ET) | verdicts | sessions |", "|---|---|---|---|---|"]
    for t in sorted(positions):
        for r in positions[t]["summary"]["runs"]:
            out.append(f"| {t} | {_t(r['start'])} | {_t(r['end'])} | {r['verdicts']} | {r['sessions']} |")
    out += ["", f"### Recent share (last {RECENT_N} verdicts)", "",
            "| ticker | verdicts | flagged | unknown | flagged share |", "|---|---|---|---|---|"]
    for t in sorted(positions):
        r = positions[t]["summary"].get("recent") or {}
        n, k = r.get("verdicts", 0), r.get("verdicts", 0) - r.get("unknown", 0)
        share = f"{r.get('flagged', 0) / k:.0%}" if k else "-"
        out.append(f"| {t} | {n} | {r.get('flagged', 0)} | {r.get('unknown', 0)} | {share} |")
    out += ["", "### Per ET day", "", "| ticker | ET day | verdicts | flagged | unknown |",
            "|---|---|---|---|---|"]
    for t in sorted(positions):
        for day, d in sorted(positions[t]["summary"]["days"].items()):
            out.append(f"| {t} | {day} | {d['verdicts']} | {d['flagged']} | {d['unknown']} |")
    out += ["", "Flags: recorded on the row, else derived by the live rule on the stored reply "
            "(derived counts those). Record only; a time stop or a brief line is Luke's."]
    return "\n".join(out) + "\n"


def _fetch(env: str, ticker: str | None) -> dict:
    import db
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}")
            sql = "SELECT ticker, opened_at FROM position_stops WHERE trading_env = %s"
            args = [env]
            if ticker:
                sql += " AND ticker = %s"
                args.append(ticker)
            cur.execute(sql, args)
            stops = cur.fetchall()
            out = {}
            for t, opened in stops:
                if opened is None:
                    continue
                cur.execute(
                    "SELECT timestamp, signal, provenance->'plan'->>'sizing_bucket', "
                    "decision->'model_output'->'catalyst'->'date', "
                    "decision->'model_output'->'expected_return_pct', "
                    "decision->>'return_malformed', decision->'malformed_fields', "
                    "decision->'stale_catalyst_streak' "
                    "FROM signals WHERE symbol = %s AND trading_env = %s "
                    "AND decision ? 'model_output' AND timestamp >= %s ORDER BY timestamp",
                    (t, env, opened))
                rows = [{"ts": ts, "action": a, "bucket": b, "catalyst_date": cd,
                         "expected_return": er, "return_malformed": rm == "true",
                         "malformed_fields": mf, "rec": rec}
                        for ts, a, b, cd, er, rm, mf, rec in cur.fetchall()]
                out[t] = {"entry_at": opened, "rows": rows}
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        db._put_conn(conn)
    return out


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--ticker")
    ap.add_argument("--env", default="live")
    a = ap.parse_args(argv)
    if os.getenv("SUPABASE_PORT") != str(READ_PORT):
        print(f"stale_catalyst_readout: run with SUPABASE_PORT={READ_PORT} (the transaction pooler)",
              file=sys.stderr)
        return 2
    data = _fetch(a.env, a.ticker.upper() if a.ticker else None)
    positions = {t: {"entry_at": d["entry_at"], "summary": position_summary(d["rows"])}
                 for t, d in data.items()}
    print(f"# Stale-catalyst streak readout ({a.env}), {len(positions)} held positions\n")
    print(render(positions), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
