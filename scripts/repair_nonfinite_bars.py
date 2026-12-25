"""Refill price_history bars whose prices are NaN or infinite.

For each such bar (all of price_history, not only the last 260 rows) it reads
Yahoo's daily bars for a window around the date, starting 10 days before it:
the bad bars were the first bar of a one-year request, which Yahoo sometimes
returns empty. A bar is refilled only when the fetched prices are finite, and
only while the stored close is still non-finite, so a good row is never
touched. Yahoo's bars are on today's split and dividend basis, as the nightly
refresh's are. A ticker whose neighbouring stored closes differ from the
fetched ones by more than 2% (another basis) is skipped and named.

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python scripts/repair_nonfinite_bars.py [--apply]

Without --apply nothing is written. Prints tickers, dates and counts, no prices.
"""
from __future__ import annotations

import argparse
import math
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

MAX_BASIS_GAP = 0.02
BAD = ("NOT (close::float8 > '-Infinity'::float8 AND close::float8 < 'Infinity'::float8 "
       "AND open::float8 > '-Infinity'::float8 AND open::float8 < 'Infinity'::float8 "
       "AND high::float8 > '-Infinity'::float8 AND high::float8 < 'Infinity'::float8 "
       "AND low::float8 > '-Infinity'::float8 AND low::float8 < 'Infinity'::float8)")


def fetch(ticker, day):
    """{date: {open, high, low, close, volume}} around day, from Yahoo."""
    import yfinance as yf
    hist = yf.Ticker(ticker).history(start=str(day - timedelta(days=10)), end=str(day + timedelta(days=8)),
                                     interval="1d")
    return {i.date(): {"open": float(r["Open"]), "high": float(r["High"]), "low": float(r["Low"]),
                       "close": float(r["Close"]),
                       "volume": int(r["Volume"]) if math.isfinite(r["Volume"]) else 0}
            for i, r in hist.iterrows()}


def judge(day, fetched: dict, stored: dict) -> tuple[str, dict | None]:
    """(status, bar to write or None). stored: {date: close} of the finite
    neighbours. ok, no_bar, not_finite, no_neighbour or other_basis."""
    bar = fetched.get(day)
    if bar is None:
        return "no_bar", None
    if not all(math.isfinite(bar[c]) and bar[c] > 0 for c in ("open", "high", "low", "close")):
        return "not_finite", None
    gaps = [abs(fetched[d]["close"] / c - 1) for d, c in stored.items()
            if d in fetched and c > 0 and math.isfinite(fetched[d]["close"])]
    if not gaps:
        return "no_neighbour", None
    return ("other_basis", None) if max(gaps) > MAX_BASIS_GAP else ("ok", bar)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--apply", action="store_true")
    a = ap.parse_args(argv)
    if os.getenv("SUPABASE_PORT") != "6543":
        sys.exit("run with SUPABASE_PORT=6543 (the transaction pooler)")
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env"))
    import db
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 30000")
            cur.execute(f"SELECT ticker, date FROM price_history WHERE {BAD} ORDER BY date, ticker")
            bad = cur.fetchall()
            near = {}
            for t, d in bad:
                cur.execute("SELECT date, close::float8 FROM price_history WHERE ticker=%s AND date BETWEEN "
                            "%s AND %s AND date <> %s", (t, d - timedelta(days=9), d + timedelta(days=7), d))
                near[(t, d)] = {x: c for x, c in cur.fetchall() if c is not None and math.isfinite(c)}
        conn.rollback()
        def one(td):
            try:
                return td, fetch(*td)
            except Exception as e:
                return td, type(e).__name__
        with ThreadPoolExecutor(4) as ex:
            got = list(ex.map(one, bad))
        tally, writes = {}, []
        for (t, d), f in got:
            status, bar = (f"fetch_failed:{f}", None) if isinstance(f, str) else judge(d, f, near[(t, d)])
            tally.setdefault(status, []).append(f"{t} {d}")
            if bar:
                writes.append((t, d, bar))
        for status, names in sorted(tally.items()):
            print(f"{status}: {len(names)}" + ("" if status == "ok" else f" ({', '.join(names)})"))
        if not a.apply:
            print(f"dry run: {len(writes)} of {len(bad)} would be refilled")
            return 0
        n = 0
        with conn.cursor() as cur:
            cur.execute("SET LOCAL statement_timeout = 30000")
            for t, d, b in writes:
                cur.execute(f"UPDATE price_history SET open=%s, high=%s, low=%s, close=%s, volume=%s "
                            f"WHERE ticker=%s AND date=%s AND {BAD}",
                            (b["open"], b["high"], b["low"], b["close"], b["volume"], t, d))
                n += cur.rowcount
        conn.commit()
        print(f"refilled {n} of {len(bad)}")
        return 0
    finally:
        conn.rollback()
        db._put_conn(conn)


if __name__ == "__main__":
    sys.exit(main())
