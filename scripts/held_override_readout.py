"""Held-override ticker readout (roadmap 04e9 N3): per ET day, the held
names' screener overrides and cooldown skips, and how many of them the 7B's
affected_tickers did not tie to the held ticker. Engineering readout, record
only; one trading_env (default live). Counts only.

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \\
        scripts/held_override_readout.py [--since 2026-11-09] [--env live]

Rows: SCREENED_IN rows whose provenance.override is "held_negative_or_rating"
(an override) and SCREENED_OUT rows whose
provenance.would_pass_held_negative.override_skipped is "cooldown" (a skip).
Rows written since the held_override_ticker record shipped carry it; older
rows are read from the same provenance (affected_tickers, override,
title_names_ticker) and counted as "derived". Per day:
  overrides, of which: no 7B list / list without the ticker / list with it,
    would_skip (a rule requiring the held ticker in the 7B's list), and the
    title naming the ticker or company;
  cooldown skips, the same split;
  "fallback": rows the keyword fallback judged (7B timeout or no JSON), whose
    ticker list is the fallback's, not the 7B's (provenance.model).
Which rule, if any, applies is Luke's (screener input); no threshold here.
One READ ONLY transaction, rolled back; port 6543 only."""
import argparse
import os
import sys
from collections import defaultdict
from datetime import date

READ_PORT = 6543
OVERRIDE = "held_negative_or_rating"


def classify(signal: str, prov: dict, ticker: str) -> dict | None:
    """The held_override_ticker record of one row, from the record itself
    when the row has one, else derived from the provenance the row already
    has. None for a row that is neither an override nor a cooldown skip."""
    if not isinstance(prov, dict):
        return None
    rec = prov.get("held_override_ticker")
    if isinstance(rec, dict) and rec.get("event") in ("override", "cooldown_skip"):
        return {**rec, "model": rec.get("model", prov.get("model")), "derived": False}
    if signal == "SCREENED_IN" and prov.get("override") == OVERRIDE:
        event = "override"
    elif signal == "SCREENED_OUT" and isinstance(prov.get("would_pass_held_negative"), dict) \
            and prov["would_pass_held_negative"].get("override_skipped") == "cooldown":
        event = "cooldown_skip"
    else:
        return None
    raw = prov.get("affected_tickers")
    tickers = [str(t).upper() for t in raw] if isinstance(raw, list) else None
    names = None if tickers is None else str(ticker).upper() in tickers
    return {"event": event, "tickers": tickers, "names_ticker": names,
            "title_names_company": prov.get("title_names_ticker"),
            "would_skip": names is not True, "model": prov.get("model"), "derived": True}


def tally(rows) -> dict:
    """rows: (et_date, signal, provenance, ticker). {date: {event: counts}}."""
    out: dict = defaultdict(lambda: defaultdict(lambda: defaultdict(int)))
    for d, signal, prov, ticker in rows:
        rec = classify(signal, prov, ticker)
        if rec is None:
            continue
        c = out[d][rec["event"]]
        c["n"] += 1
        c["no_list"] += rec["names_ticker"] is None
        c["list_without_ticker"] += rec["names_ticker"] is False
        c["list_with_ticker"] += rec["names_ticker"] is True
        c["would_skip"] += bool(rec["would_skip"])
        c["title_names"] += rec.get("title_names_company") is True
        c["derived"] += rec["derived"]
        c["fallback"] += rec.get("model") == "keyword_fallback"
    return out


def _pct(a, b):
    return f"{100 * a / b:.0f}%" if b else "-"


def readout(out: dict) -> str:
    lines = ["| ET date | overrides | would_skip | no 7B list | list w/o ticker | title names it "
             "| cooldown skips | would_skip | derived rows | keyword fallback |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    tot = defaultdict(lambda: defaultdict(int))
    for d in sorted(out):
        o, s = out[d]["override"], out[d]["cooldown_skip"]
        for ev, c in (("override", o), ("cooldown_skip", s)):
            for k, v in c.items():
                tot[ev][k] += v
        lines.append(f"| {d} | {o['n']} | {o['would_skip']} ({_pct(o['would_skip'], o['n'])}) "
                     f"| {o['no_list']} | {o['list_without_ticker']} | {o['title_names']} "
                     f"| {s['n']} | {s['would_skip']} | {o['derived'] + s['derived']} "
                     f"| {o['fallback'] + s['fallback']} |")
    o, s = tot["override"], tot["cooldown_skip"]
    lines.append(f"| all | {o['n']} | {o['would_skip']} ({_pct(o['would_skip'], o['n'])}) "
                 f"| {o['no_list']} | {o['list_without_ticker']} | {o['title_names']} "
                 f"| {s['n']} | {s['would_skip']} | {o['derived'] + s['derived']} "
                 f"| {o['fallback'] + s['fallback']} |")
    lines.append("")
    lines.append("would_skip: a rule requiring the held ticker in the 7B's affected_tickers "
                 "would not have overridden. Keyword fallback: the keyword fallback judged the "
                 "row, so its list is the fallback's, not the 7B's. Record only; the rule is a "
                 "research choice (Luke).")
    return "\n".join(lines)


def _fetch(since: date, env: str):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    import db
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = 30000")
            cur.execute(
                "SELECT (timestamp AT TIME ZONE 'America/New_York')::date, signal, provenance, symbol "
                "FROM signals WHERE trading_env = %s AND timestamp >= %s "
                "AND ((signal = 'SCREENED_IN' AND provenance->>'override' = %s) OR "
                "(signal = 'SCREENED_OUT' AND "
                "provenance->'would_pass_held_negative'->>'override_skipped' = 'cooldown') OR "
                "jsonb_typeof(provenance->'held_override_ticker') = 'object') "
                "ORDER BY timestamp", (env, since.isoformat(), OVERRIDE))
            return [(str(d), s, p, t) for d, s, p, t in cur.fetchall()]
    finally:
        conn.rollback()
        db._put_conn(conn)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--since", default="2026-11-09", type=date.fromisoformat)
    ap.add_argument("--env", default="live")
    a = ap.parse_args(argv)
    if os.getenv("SUPABASE_PORT") != str(READ_PORT):
        print(f"run with SUPABASE_PORT={READ_PORT} (the transaction pooler)", file=sys.stderr)
        return 2
    print(f"Held-override ticker readout, {a.env}, ET dates from {a.since}")
    print(readout(tally(_fetch(a.since, a.env))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
