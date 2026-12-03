"""Gate-route readout: per ET day, the 72B verdict calls and their minutes,
and how many of them (and how many minutes) went to names the live buy
gates would have blocked (agents/crew.py:_gate_route_record, recorded on
each verdict row as decision.gate_route; roadmap 04ee). Evidence for the
gate-aware routing decision, which is Luke's.

Engineering readout, not a study analysis. Facts only, no thresholds:
  - verdicts: 72B verdict rows (signals rows with a model reply,
    decision ? 'model_output'), and their call minutes (the reply's
    llm_call.total_duration);
  - evaluated: non-buy verdicts carrying an evaluated gate_route record;
  - buys (route): OPEN/ADD verdicts, whose record is not evaluated
    ("basis": "route"): the route's own row holds their gate outcome;
  - sells: TRIM/EXIT verdicts, not evaluated ("basis": "sell"; a buy gate
    says nothing about a sell), and not counted as would block;
  - unrecorded: verdicts before the record existed, or with the switch off;
  - would block: an evaluated verdict on a name the gates would have
    blocked for an OPEN/ADD at that moment, or a buy verdict the route
    stopped (live-blocked, below); split into would_skip (not held) and
    would_reroute (held, from the record's held test), and by the first
    blocking gate (for a buy, read from the route row). A buy the route did
    not stop either passed the gates or stopped before them (the rebuy
    cooldown, the catalyst or sizing checks): not counted as would block;
  - live-blocked: verdicts the route actually stopped at the entry gate
    (an OPEN/ADD) or at the pending-approval check (any action): an
    ENTRY_GATE_BLOCKED or ROUTE_APPROVAL_PENDING row with the verdict's
    prompt_sha (a deferred retry's gate row is not counted). Also covers
    days before the record.
A per-ticker table lists the names with would-block verdicts.

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \\
        scripts/gate_route_readout.py [--since 2026-11-24] [--until 2026-11-25] \\
        [--ticker NVDA] [--env live] [--out FILE]

Read-only: one transaction opened READ ONLY with a short statement timeout,
then rolled back. Refuses to run unless SUPABASE_PORT is 6543 (the
transaction pooler), so it never takes one of the bot's session slots.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

NY = ZoneInfo("America/New_York")
STATEMENT_TIMEOUT_MS = 30000
READ_PORT = 6543
LIVE_BLOCK_KINDS = ("ENTRY_GATE_BLOCKED", "ROUTE_APPROVAL_PENDING")


def _minutes(ns) -> float:
    """Ollama's total_duration (nanoseconds) in minutes; 0 when missing."""
    try:
        return float(ns) / 6e10 if ns is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def _bucket():
    return {"n": 0, "min": 0.0}


def _add(b: dict, minutes: float) -> None:
    b["n"] += 1
    b["min"] += minutes


def summarise(rows: list[dict]) -> dict:
    """Per ET day and per (day, ticker) totals from verdict rows ({ticker,
    timestamp, action, duration_ns, gate_route (dict or None), live_blocked
    (bool), live_gate (the route row's first blocking gate, or None)}).
    Pure."""
    days: dict = {}
    tickers: dict = {}
    for r in rows:
        day = r["timestamp"].astimezone(NY).date().isoformat()
        d = days.setdefault(day, {k: _bucket() for k in (
            "verdicts", "recorded", "route_basis", "sell_basis", "unrecorded", "record_error",
            "would_block", "would_skip", "would_reroute", "live_blocked")} | {"by_gate": {}})
        m = _minutes(r.get("duration_ns"))
        _add(d["verdicts"], m)
        if r.get("live_blocked"):
            _add(d["live_blocked"], m)
        g = r.get("gate_route")
        if not isinstance(g, dict):
            _add(d["unrecorded"], m)
            continue
        if "error" in g and "gate_would_block" not in g:
            _add(d["record_error"], m)
            continue
        if g.get("evaluated") is False and g.get("basis") == "sell":
            _add(d["sell_basis"], m)
            continue
        if g.get("evaluated") is False:
            # A buy verdict: the route's own gate row holds the outcome.
            _add(d["route_basis"], m)
            if not r.get("live_blocked"):
                continue
            gate, held = (r.get("live_gate") or "unknown") + " (route row)", bool(g.get("held"))
        else:
            _add(d["recorded"], m)
            if not g.get("gate_would_block"):
                continue
            gate, held = (g.get("gate") or "unknown") + " (record)", bool(g.get("held"))
        _add(d["would_block"], m)
        _add(d["would_reroute" if held else "would_skip"], m)
        _add(d["by_gate"].setdefault(gate, _bucket()), m)
        t = tickers.setdefault((day, r["ticker"]), {"held": set(), "actions": {}} | {"b": _bucket()})
        _add(t["b"], m)
        t["held"].add(held)
        t["actions"][r.get("action")] = t["actions"].get(r.get("action"), 0) + 1
    return {"days": days, "tickers": tickers}


def route_gate(kind: str, stop, trend, loser) -> str:
    """The first blocking gate of a route row, in the route's order. Pure."""
    if kind == "ROUTE_APPROVAL_PENDING":
        return "approval_pending"
    for name, v in (("stopout", stop), ("trend", trend), ("add_loser", loser)):
        if str(v).lower() == "true":
            return name
    return "entry_gate"


def _cell(b: dict) -> str:
    return f"{b['n']} / {b['min']:.1f}"


def render(summary: dict, title: str) -> str:
    """Markdown tables from summarise(). Counts / minutes in each cell."""
    out = [f"## {title}", "", "Each cell: verdicts / 72B call minutes.", "",
           "| ET day | verdicts | evaluated (no route) | buys (route) | sells | unrecorded "
           "| record error | would block | would_skip (not held) | would_reroute (held) | live-blocked |",
           "|---|---|---|---|---|---|---|---|---|---|---|"]
    for day in sorted(summary["days"]):
        d = summary["days"][day]
        out.append(f"| {day} | " + " | ".join(_cell(d[k]) for k in (
            "verdicts", "recorded", "route_basis", "sell_basis", "unrecorded", "record_error",
            "would_block", "would_skip", "would_reroute", "live_blocked")) + " |")
    out += ["", "### Would block, by the first blocking gate", "",
            "| ET day | gate | verdicts / minutes |", "|---|---|---|"]
    for day in sorted(summary["days"]):
        for gate, b in sorted(summary["days"][day]["by_gate"].items()):
            out.append(f"| {day} | {gate} | {_cell(b)} |")
    out += ["", "### Would block, by ticker", "",
            "| ET day | ticker | held | verdicts / minutes | model actions |", "|---|---|---|---|---|"]
    for (day, ticker) in sorted(summary["tickers"]):
        t = summary["tickers"][(day, ticker)]
        held = "/".join("yes" if h else "no" for h in sorted(t["held"], reverse=True))
        acts = ", ".join(f"{a} {n}" for a, n in sorted(t["actions"].items(), key=lambda kv: str(kv[0])))
        out.append(f"| {day} | {ticker} | {held} | {_cell(t['b'])} | {acts} |")
    return "\n".join(out) + "\n"


def _fetch(since: date, until: date, env: str, ticker: str | None) -> list[dict]:
    """72B verdict rows from since (ET midnight) to until (exclusive),
    oldest first, each with live_blocked from the route rows in the span."""
    import db
    start = datetime.combine(since, time(0), tzinfo=NY)
    end = datetime.combine(until, time(0), tzinfo=NY)
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")   # this transaction only, not the pooled conn
            cur.execute(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}")
            sql = ("SELECT id, symbol, timestamp, signal, provenance->'llm_call'->>'total_duration', "
                   "decision->'gate_route', provenance->>'prompt_sha' "
                   "FROM signals WHERE trading_env=%s AND decision ? 'model_output' "
                   "AND timestamp >= %s AND timestamp < %s")
            args = [env, start, end]
            if ticker:
                sql += " AND symbol = %s"
                args.append(ticker)
            cur.execute(sql + " ORDER BY timestamp", args)
            verdicts = cur.fetchall()
            cur.execute("SELECT provenance->>'prompt_sha', signal, "
                        "decision->'entry_gate'->'stopout'->>'blocked', "
                        "decision->'entry_gate'->'trend'->>'blocked', "
                        "decision->'entry_gate'->'add_loser'->>'blocked' FROM signals "
                        "WHERE trading_env=%s AND signal IN %s AND timestamp >= %s AND timestamp < %s "
                        "AND provenance ? 'prompt_sha' "
                        "AND NOT COALESCE(decision->'entry_gate' ? 'path', false) ORDER BY timestamp",
                        (env, LIVE_BLOCK_KINDS, start, end + timedelta(days=1)))
            blocked = {}
            for sha, kind, stop, trend, loser in cur.fetchall():
                blocked.setdefault(sha, route_gate(kind, stop, trend, loser))
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        db._put_conn(conn)
    return [{"signal_id": i, "ticker": s, "timestamp": ts, "action": a, "duration_ns": dur,
             "gate_route": g, "live_blocked": bool(p) and p in blocked,
             "live_gate": blocked.get(p) if p else None}
            for i, s, ts, a, dur, g, p in verdicts]


def _git_head() -> str:
    try:
        out = subprocess.run(["git", "-C", ROOT, "rev-parse", "--short", "HEAD"],
                             capture_output=True, text=True, timeout=10).stdout.strip()
        return out or "unknown"
    except Exception:
        return "unknown"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    today = datetime.now(NY).date()
    ap.add_argument("--since", default=today.isoformat())
    ap.add_argument("--until", help="ET date, exclusive (default: tomorrow)")
    ap.add_argument("--ticker")
    ap.add_argument("--env", default="live")
    ap.add_argument("--out")
    a = ap.parse_args(argv)
    if os.getenv("SUPABASE_PORT") != str(READ_PORT):
        print(f"gate_route_readout: run with SUPABASE_PORT={READ_PORT} (the transaction pooler)",
              file=sys.stderr)
        return 2
    since = date.fromisoformat(a.since)
    until = date.fromisoformat(a.until) if a.until else today + timedelta(days=1)
    rows = _fetch(since, until, a.env, a.ticker.upper() if a.ticker else None)
    head = [f"# Gate-route readout ({a.env}) {since} to {until} (exclusive)"
            + (f", {a.ticker.upper()}" if a.ticker else ""), "",
            f"Code {_git_head()}. 72B verdicts: {len(rows)}. Facts only, no thresholds. "
            "would_skip / would_reroute are a record: routing is unchanged.", ""]
    text = "\n".join(head) + "\n" + render(summarise(rows), "Per ET day")
    if a.out:
        with open(a.out, "w") as fh:
            fh.write(text)
    print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
