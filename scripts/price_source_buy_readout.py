"""Price-source buy readout (roadmap 04ee): per ET day, the OPEN/ADD
verdicts whose brief price was the daily-bar fallback or stale during
regular hours, and the gap from the brief price to the sizing quote where
one was taken. Engineering readout, read-only; one trading_env (default
live).

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \\
        scripts/price_source_buy_readout.py [--since 2026-11-17] [--env live]

Rows: every OPEN/ADD verdict (signals) on an ET date from --since. Its
price_source_buy record, when a route row (decision.price_source_buy) or its
approval (risk_json.price_source_buy) carries one, joined on the verdict's
signal_id; the approval's copy has the sizing gap. With a record, the flag,
its reasons and minutes_since_open are the record's (stale_in_rth there is
judged at route time on the NYSE calendar, holidays included). Without one
they are derived from the verdict's own trigger (brief_price_quote_source,
brief_price_is_stale) and the verdict's ET time ("derived"; regular hours
there are 09:30-16:00 ET on weekdays, holidays not excluded). Per day:
  buy verdicts; would_block (daily_fallback or stale_in_rth); each reason;
  unknown (no brief price record on the trigger); recorded / derived;
  the gap brief -> sizing quote of the would-block buys that were sized
  (median, and the one furthest from 0), in percent;
  would_block within the first 30 min after 09:30.
A rule that blocks on it would be a buy gate (Luke's); no threshold here.
One READ ONLY transaction, rolled back; port 6543 only."""
import argparse
import os
import statistics
import sys
from collections import defaultdict
from datetime import date, datetime, time

READ_PORT = 6543
_OPEN, _CLOSE = time(9, 30), time(16, 0)


def _reasons(trig: dict, d: str, hhmm: str) -> list | None:
    """The record's reasons from a verdict's trigger and ET time; None when
    the trigger has no brief price record."""
    trig = trig if isinstance(trig, dict) else {}
    if trig.get("brief_price_source") is None and trig.get("brief_price_quote_source") is None:
        return None
    t = datetime.strptime(hhmm, "%H:%M").time()
    rth = date.fromisoformat(d).weekday() < 5 and _OPEN <= t < _CLOSE
    out = []
    if trig.get("brief_price_quote_source") == "daily_fallback":
        out.append("daily_fallback")
    if trig.get("brief_price_is_stale") is True and rth:
        out.append("stale_in_rth")
    return out


def _minutes_since_open(hhmm: str) -> float:
    t = datetime.strptime(hhmm, "%H:%M")
    return (t.hour * 60 + t.minute) - (_OPEN.hour * 60 + _OPEN.minute)


def tally(verdicts, records: dict) -> dict:
    """verdicts: (signal_id, et_date, et_hhmm, ticker, action, trigger);
    records: {signal_id: price_source_buy record}. {date: counts}."""
    out: dict = defaultdict(lambda: defaultdict(int))
    for sid, d, hhmm, _ticker, _action, trig in verdicts:
        c = out[d]
        c["buys"] += 1
        reasons = _reasons(trig, d, hhmm)
        rec = records.get(sid)
        if isinstance(rec, dict) and "would_block_price_source" in rec:
            c["recorded"] += 1
            wb = rec.get("would_block_price_source")
            reasons = rec.get("reasons") if isinstance(rec.get("reasons"), list) else []
            mso = rec.get("minutes_since_open")          # None: not a trading day, or pre-open
        else:
            wb = None if reasons is None else bool(reasons)
            c["derived"] += wb is not None
            mso = (_minutes_since_open(hhmm) if date.fromisoformat(d).weekday() < 5 else None)
        if wb is None:
            c["unknown"] += 1
            continue
        for r in reasons or []:
            if r in ("daily_fallback", "stale_in_rth"):
                c[r] += 1
        if wb:
            c["would_block"] += 1
            if isinstance(mso, (int, float)) and 0 <= mso < 30:
                c["first30"] += 1
            gap = (rec or {}).get("brief_vs_fresh_pct")
            if isinstance(gap, (int, float)):
                c.setdefault("gaps_blocked", []).append(float(gap))
    for c in out.values():
        c.setdefault("gaps_blocked", [])
    return out


def _gap_cells(gaps):
    if not gaps:
        return "- | -"
    far = max(gaps, key=abs)
    return f"{statistics.median(gaps):.2f} | {far:.2f}"


def readout(out: dict) -> str:
    lines = ["| ET date | buy verdicts | would_block | daily_fallback | stale_in_rth | unknown "
             "| recorded | gap median % | gap furthest % | sized | first 30 min | derived |",
             "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for d in sorted(out):
        c = out[d]
        lines.append(f"| {d} | {c['buys']} | {c['would_block']} | {c['daily_fallback']} "
                     f"| {c['stale_in_rth']} | {c['unknown']} | {c['recorded']} "
                     f"| {_gap_cells(c['gaps_blocked'])} | {len(c['gaps_blocked'])} "
                     f"| {c['first30']} | {c['derived']} |")
    lines.append("")
    lines.append("would_block: the brief's price was the daily-bar fallback, or stale during "
                 "regular hours. Gap: sizing quote vs brief price, for would-block buys that "
                 "were sized. Record only; a rule that blocks on it is a buy gate (Luke).")
    return "\n".join(lines)


def _fetch(since: date, env: str):
    sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # after PYTHONPATH
    import db
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = 30000")
            cur.execute(
                "SELECT id, (timestamp AT TIME ZONE 'America/New_York')::date, "
                "to_char(timestamp AT TIME ZONE 'America/New_York', 'HH24:MI'), symbol, signal, "
                "provenance->'trigger' FROM signals WHERE trading_env = %s "
                "AND (timestamp AT TIME ZONE 'America/New_York')::date >= %s "
                "AND signal IN ('OPEN', 'ADD') ORDER BY timestamp", (env, since.isoformat()))
            verdicts = [(i, str(d), t, s, a, tr) for i, d, t, s, a, tr in cur.fetchall()]
            cur.execute(
                "SELECT (provenance->>'signal_id')::int, decision->'price_source_buy' FROM signals "
                "WHERE trading_env = %s AND (timestamp AT TIME ZONE 'America/New_York')::date >= %s "
                "AND decision ? 'price_source_buy' "
                "AND provenance->>'signal_id' ~ '^[0-9]+$'", (env, since.isoformat()))
            records = {sid: rec for sid, rec in cur.fetchall()}
            cur.execute(
                "SELECT signal_id, risk_json->'price_source_buy' FROM pending_approvals "
                "WHERE trading_env = %s AND (timestamp AT TIME ZONE 'America/New_York')::date >= %s "
                "AND signal_id IS NOT NULL "
                "AND risk_json ? 'price_source_buy'", (env, since.isoformat()))
            records.update({sid: rec for sid, rec in cur.fetchall()})   # the sized copy wins
            return verdicts, records
    finally:
        conn.rollback()
        db._put_conn(conn)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--since", default="2026-11-17", type=date.fromisoformat)
    ap.add_argument("--env", default="live")
    a = ap.parse_args(argv)
    if os.getenv("SUPABASE_PORT") != str(READ_PORT):
        print(f"run with SUPABASE_PORT={READ_PORT} (the transaction pooler)", file=sys.stderr)
        return 2
    verdicts, records = _fetch(a.since, a.env)
    print(f"Price-source buy readout, {a.env}, ET dates from {a.since}\n")
    print(readout(tally(verdicts, records)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
