"""Stale-earnings-fact readout (roadmap 04eg): per ET day, the earnings-like
screened items, how many the screener passed, and how many of those came
more than STALE_EARNINGS_FACT_SESSIONS NYSE sessions after the ticker's last
report. Engineering readout, read-only; one trading_env (default live).

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \\
        scripts/stale_earnings_readout.py [--since 2026-11-17] [--env live]

Rows: SCREENED_IN (passed) and SCREENED_OUT signal rows on an ET date from
--since. A row whose provenance carries stale_earnings_fact uses that record
("recorded"; a null record is an item that wasn't earnings-like). A row
without the key (before the record shipped, or with it switched off) is
derived when its title reads like a print (the screener's title pattern; an
8-K's Item 2.02 isn't visible from the row): last report date from the
current earnings_calendar, else earnings_calendar_history, on or before the
row's ET date ("derived"; the calendars as they are now, not as of the row).
Sessions are NYSE sessions after the report up to and including the ET date.
Per day: earnings-like screens; passed; passed stale / not stale / unknown
(no report date, or the read failed); screened-out stale; the passed stale
tickers; recorded / derived. A rule that acts on it would change the screen
or the brief (Luke's); no threshold beyond the engineering default here.
One READ ONLY transaction, rolled back; port 6543 only."""
import argparse
import os
import sys
from collections import defaultdict
from datetime import date, datetime, timedelta

READ_PORT = 6543
_SOURCES = ("earnings_calendar", "earnings_calendar_history")


def _sessions_after(last: date, day: date, holidays) -> int:
    """NYSE sessions in (last, day]."""
    n, d = 0, last
    while d < day:
        d += timedelta(days=1)
        n += d.weekday() < 5 and d not in holidays
    return n


def derive(day: date, dates_by_src: dict, limit: int, holidays) -> dict:
    """The record's date fields for one ticker and ET day from its calendar
    dates ({source: [date, ...]})."""
    rec = {"last_report_date": None, "sessions_since_report": None, "stale_earnings_fact": None}
    for s in _SOURCES:
        past = sorted(d for d in dates_by_src.get(s) or [] if d <= day)
        if past:
            n = _sessions_after(past[-1], day, holidays)
            rec.update(last_report_date=past[-1].isoformat(), sessions_since_report=n,
                       stale_earnings_fact=n > limit)
            break
    return rec


def tally(rows, dates: dict, limit: int, holidays, title_re) -> dict:
    """rows: (et_date, signal, ticker, has_key, record, title).
    dates: {ticker: {source: [date, ...]}}. {date: counts}."""
    out: dict = defaultdict(lambda: defaultdict(int))
    for d, signal, ticker, has_key, rec, title in rows:
        if has_key:
            if not isinstance(rec, dict):
                continue                                  # not earnings-like
            how = "recorded"
        else:
            if not title or not title_re.search(title):
                continue
            rec = derive(date.fromisoformat(d), dates.get(ticker) or {}, limit, holidays)
            how = "derived"
        c = out[d]
        c[how] += 1
        c["screens"] += 1
        stale = rec.get("stale_earnings_fact")
        if signal == "SCREENED_IN":
            c["passed"] += 1
            key = "passed_unknown" if stale is None else "passed_stale" if stale else "passed_fresh"
            c[key] += 1
            if stale:
                c.setdefault("stale_tickers", []).append(
                    f"{ticker} ({rec.get('sessions_since_report')})")
        elif stale:
            c["out_stale"] += 1
    for c in out.values():
        c.setdefault("stale_tickers", [])
    return out


def readout(out: dict, limit: int) -> str:
    lines = ["| ET date | earnings-like screens | passed | passed stale | passed not stale "
             "| passed unknown | screened-out stale | passed stale tickers (sessions) "
             "| recorded | derived |",
             "|---|---|---|---|---|---|---|---|---|---|"]
    for d in sorted(out):
        c = out[d]
        lines.append(f"| {d} | {c['screens']} | {c['passed']} | {c['passed_stale']} "
                     f"| {c['passed_fresh']} | {c['passed_unknown']} | {c['out_stale']} "
                     f"| {', '.join(c['stale_tickers']) or '-'} | {c['recorded']} "
                     f"| {c['derived']} |")
    lines.append("")
    lines.append(f"Stale: more than {limit} NYSE sessions after the ticker's last report date. "
                 "Record only; acting on it would change the screen or the brief (Luke).")
    return "\n".join(lines)


def _as_day(v):
    if isinstance(v, datetime):
        return v.date()
    return v if isinstance(v, date) else date.fromisoformat(str(v)[:10])


def _fetch(since: date, env: str):
    sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))   # after PYTHONPATH
    import db
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = 30000")
            cur.execute(
                "SELECT (timestamp AT TIME ZONE 'America/New_York')::date, signal, symbol, "
                "provenance ? 'stale_earnings_fact', provenance->'stale_earnings_fact', "
                "decision->>'title' FROM signals WHERE trading_env = %s "
                "AND (timestamp AT TIME ZONE 'America/New_York')::date >= %s "
                "AND signal IN ('SCREENED_IN', 'SCREENED_OUT') ORDER BY timestamp",
                (env, since.isoformat()))
            rows = [(str(d), s, t, bool(k), r, ti) for d, s, t, k, r, ti in cur.fetchall()]
            tickers = sorted({r[2] for r in rows if not r[3] and r[2]})
            dates: dict = defaultdict(lambda: defaultdict(list))
            if tickers:
                cur.execute(
                    "SELECT ticker, earnings_date, 'earnings_calendar' FROM earnings_calendar "
                    "WHERE ticker = ANY(%s) AND earnings_date IS NOT NULL "
                    "UNION SELECT ticker, earnings_date, 'earnings_calendar_history' "
                    "FROM earnings_calendar_history WHERE ticker = ANY(%s)", (tickers, tickers))
                for t, d, s in cur.fetchall():
                    dates[t][s].append(_as_day(d))
            return rows, dates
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
    import config
    from agents.screener import _EARNINGS_TITLE
    from market_calendar import NYSE_HOLIDAYS
    limit = int(getattr(config, "STALE_EARNINGS_FACT_SESSIONS", 5))
    rows, dates = _fetch(a.since, a.env)
    print(f"Stale-earnings-fact readout, {a.env}, ET dates from {a.since}\n")
    print(readout(tally(rows, dates, limit, NYSE_HOLIDAYS, _EARNINGS_TITLE), limit))
    return 0


if __name__ == "__main__":
    sys.exit(main())
