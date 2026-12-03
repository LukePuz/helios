"""Wider-tone readout (roadmap 04eg): per ET day, the held names' items that
stayed screened out after the held-negative override, and how many of them
the override would have sent to the analyst with the record-only candidate
words (config.TONE_NEG_WIDER_CANDIDATES) added to the screener's tone list
(agents/screener.py:_wider_tone_record, provenance.would_override_wider_tone).
Engineering readout, record only; one trading_env (default live). Counts
only, no thresholds. Widening the live list is Luke's (screener input).

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \\
        scripts/wider_tone_readout.py [--since 2026-11-25] [--until 2026-11-26] [--env live]

Per day:
  recorded: held, screened-out items with no override (rows carrying the
    record);
  would override: of those, headlines whose tone the live list read as
    neither neg nor mixed and the wider list does;
  cooldown key live: of those, the headline cooldown key existed at the
    screen (cooldown_active), so the live override would still have been
    skipped at that moment;
  cooldown replay: of those, suppressed by a 4 h per-ticker replay of the
    headline cooldown: the live headline overrides (SCREENED_IN rows with
    the override, source not analyst_ratings) set it, and so does each
    would-override that the replay lets through. A live override that falls
    inside a would-override's window is still counted as it happened (the
    replay doesn't remove live overrides);
  would fire: would override minus cooldown replay.
Then the would-overrides by matched word and by ticker.

One READ ONLY transaction with a statement timeout, rolled back. Refuses to
run unless SUPABASE_PORT is 6543 (the transaction pooler).
"""
from __future__ import annotations

import argparse
import os
import sys
from collections import defaultdict
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

NY = ZoneInfo("America/New_York")
READ_PORT = 6543
STATEMENT_TIMEOUT_MS = 30000
OVERRIDE = "held_negative_or_rating"
COOLDOWN = timedelta(hours=4)      # agents/screener.py:_HELD_OVERRIDE_COOLDOWN_S


def replay(events: list[dict]) -> set:
    """events: {"ticker", "ts", "kind": "override" | "would", "id"}. The ids of
    the "would" events a 4 h per-ticker headline cooldown would suppress
    (see the module note). Pure."""
    last: dict = {}
    suppressed = set()
    for e in sorted(events, key=lambda e: (e["ts"], e["kind"] != "override")):
        t = e["ticker"]
        if e["kind"] == "override":
            last[t] = e["ts"]
            continue
        if t in last and e["ts"] - last[t] < COOLDOWN:
            suppressed.add(e["id"])
            continue
        last[t] = e["ts"]
    return suppressed


def summarise(records: list[dict], overrides: list[dict]) -> dict:
    """records: {"id", "ticker", "ts", "rec"} from SCREENED_OUT rows with the
    record; overrides: {"ticker", "ts"} live headline overrides. Pure."""
    events = [{"ticker": o["ticker"], "ts": o["ts"], "kind": "override", "id": None}
              for o in overrides]
    events += [{"ticker": r["ticker"], "ts": r["ts"], "kind": "would", "id": r["id"]}
               for r in records if isinstance(r["rec"], dict)
               and r["rec"].get("would_override_wider_tone") is True]
    suppressed = replay(events)
    days: dict = {}
    words: dict = defaultdict(lambda: defaultdict(int))
    tickers: dict = defaultdict(lambda: defaultdict(int))
    for r in records:
        rec = r["rec"]
        day = r["ts"].astimezone(NY).date().isoformat()
        d = days.setdefault(day, defaultdict(int))
        if not isinstance(rec, dict) or "error" in rec:
            d["record_error"] += 1
            continue
        d["recorded"] += 1
        if rec.get("would_override_wider_tone") is not True:
            continue
        d["would_override"] += 1
        d["cooldown_key_live"] += rec.get("cooldown_active") is True
        d["cooldown_unread"] += rec.get("cooldown_active") is None
        if r["id"] in suppressed:
            d["cooldown_replay"] += 1
        else:
            d["would_fire"] += 1
        for w in rec.get("matched") or []:
            words[day][w] += 1
        tickers[day][r["ticker"]] += 1
    return {"days": days, "words": words, "tickers": tickers}


def render(s: dict) -> str:
    out = ["| ET day | recorded | would override | cooldown key live | cooldown replay "
           "| would fire | key unreadable | record error |", "|---|---|---|---|---|---|---|---|"]
    for day in sorted(s["days"]):
        d = s["days"][day]
        out.append(f"| {day} | {d['recorded']} | {d['would_override']} | {d['cooldown_key_live']} "
                   f"| {d['cooldown_replay']} | {d['would_fire']} | {d['cooldown_unread']} "
                   f"| {d['record_error']} |")
    out += ["", "### Would override, by matched word", "", "| ET day | word | items |", "|---|---|---|"]
    for day in sorted(s["words"]):
        for w, n in sorted(s["words"][day].items(), key=lambda kv: (-kv[1], kv[0])):
            out.append(f"| {day} | {w} | {n} |")
    out += ["", "### Would override, by ticker", "", "| ET day | ticker | items |", "|---|---|---|"]
    for day in sorted(s["tickers"]):
        for t, n in sorted(s["tickers"][day].items()):
            out.append(f"| {day} | {t} | {n} |")
    out += ["", "Record only: the screener's tone list and the override are unchanged; "
            "the candidate list is an engineering default, and widening the live list is Luke's."]
    return "\n".join(out) + "\n"


def _fetch(since: date, until: date, env: str):
    sys.path.insert(0, ROOT)
    import db
    start = datetime.combine(since, time(0), tzinfo=NY)
    end = datetime.combine(until, time(0), tzinfo=NY)
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}")
            cur.execute("SELECT id, symbol, timestamp, provenance->'would_override_wider_tone' "
                        "FROM signals WHERE trading_env = %s AND signal = 'SCREENED_OUT' "
                        "AND timestamp >= %s AND timestamp < %s "
                        "AND jsonb_typeof(provenance->'would_override_wider_tone') = 'object' "
                        "ORDER BY timestamp", (env, start, end))
            records = [{"id": i, "ticker": s, "ts": ts, "rec": rec}
                       for i, s, ts, rec in cur.fetchall()]
            # From one cooldown before the span, so an override just before
            # since still suppresses.
            cur.execute("SELECT symbol, timestamp FROM signals WHERE trading_env = %s "
                        "AND signal = 'SCREENED_IN' AND provenance->>'override' = %s "
                        "AND COALESCE(provenance->>'source', '') <> 'analyst_ratings' "
                        "AND timestamp >= %s AND timestamp < %s ORDER BY timestamp",
                        (env, OVERRIDE, start - COOLDOWN, end))
            overrides = [{"ticker": s, "ts": ts} for s, ts in cur.fetchall()]
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        db._put_conn(conn)
    return records, overrides


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    today = datetime.now(NY).date()
    ap.add_argument("--since", default=today.isoformat())
    ap.add_argument("--until", help="ET date, exclusive (default: tomorrow)")
    ap.add_argument("--env", default="live")
    a = ap.parse_args(argv)
    if os.getenv("SUPABASE_PORT") != str(READ_PORT):
        print(f"wider_tone_readout: run with SUPABASE_PORT={READ_PORT} (the transaction pooler)",
              file=sys.stderr)
        return 2
    since = date.fromisoformat(a.since)
    until = date.fromisoformat(a.until) if a.until else today + timedelta(days=1)
    records, overrides = _fetch(since, until, a.env)
    print(f"# Wider-tone readout ({a.env}) {since} to {until} (exclusive)\n")
    print(render(summarise(records, overrides)), end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
