"""Archive one-minute prices for the watchlist and the benchmarks, one file per
trading day, so the market price at any past decision can be looked up later.

Yahoo keeps one-minute bars for about 30 days and then drops them. Each run
writes every finished trading day of the last --days days that has no file
yet, so a missed run is caught up by the next one:

  DIR/YYYY-MM-DD.csv.gz   ticker,time_utc,open,high,low,close,volume
                          (bar start; pre- and post-market included; prices
                          as traded, not adjusted for dividends)
  DIR/manifest.csv        one line per file: date, tickers, rows, missing
                          tickers, SHA-256 of the file, fetch time

These are raw market prices. No bid or ask (Yahoo has none), no verdict is
read and nothing is computed from them. A day is written once SPY and at least
MIN_SHARE of the names have bars; an incomplete day waits for the next run,
until it is LAST_CHANCE_DAYS old, when what there is gets written and the
missing names are listed. An existing file is never rewritten.

    venv/bin/python scripts/minute_bars_daily.py --out DIR [--days 7]
"""
from __future__ import annotations

import argparse
import csv
import gzip
import hashlib
import io
import math
import os
import sys
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

NY = ZoneInfo("America/New_York")
BENCHMARKS = ["SPY", "QQQ", "XLK"]
MIN_SHARE = 0.9
LAST_CHANCE_DAYS = 5
YAHOO_DAYS = 29
CHUNK_DAYS = 7
HEADER = ["ticker", "time_utc", "open", "high", "low", "close", "volume"]
MANIFEST = ["date", "tickers", "rows", "missing", "sha256", "fetched_at"]


def due_days(out: str, today: date, days: int, holidays) -> list[date]:
    """Finished trading days in the last `days` days without a file, oldest first."""
    span = [today - timedelta(days=n) for n in range(min(days, YAHOO_DAYS), 0, -1)]
    return [d for d in span if d.weekday() < 5 and d not in holidays
            and not os.path.exists(os.path.join(out, f"{d}.csv.gz"))]


def fetch(tickers, start: date, end: date) -> dict:
    """{date: {ticker: [(time_utc, o, h, l, c, v)]}} for [start, end)."""
    import yfinance as yf
    data = yf.download(tickers, start=str(start), end=str(end), interval="1m", prepost=True,
                       auto_adjust=False, group_by="ticker", progress=False, threads=4)
    out: dict = {}
    for t in tickers:
        if t not in data.columns.get_level_values(0):
            continue
        for ts, r in data[t].iterrows():
            px = [float(r[c]) for c in ("Open", "High", "Low", "Close")]
            if not all(math.isfinite(x) for x in px):
                continue
            v = float(r["Volume"])
            day = ts.tz_convert(NY).date()
            out.setdefault(day, {}).setdefault(t, []).append(
                (ts.tz_convert("UTC").strftime("%Y-%m-%dT%H:%MZ"), *px, int(v) if math.isfinite(v) else 0))
    return out


def ready(got: dict, tickers, day: date, today: date) -> bool:
    if "SPY" not in got:
        return False
    return len(got) >= MIN_SHARE * len(tickers) or (today - day).days >= LAST_CHANCE_DAYS


def write_day(out: str, day: date, got: dict, tickers, now: datetime) -> int:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(HEADER)
    rows = 0
    for t in sorted(got):
        for b in got[t]:
            w.writerow([t, b[0], *(round(x, 4) for x in b[1:5]), b[5]])
            rows += 1
    blob = gzip.compress(buf.getvalue().encode(), mtime=0)
    path = os.path.join(out, f"{day}.csv.gz")
    with open(path + ".tmp", "wb") as f:
        f.write(blob)
    os.replace(path + ".tmp", path)
    man = os.path.join(out, "manifest.csv")
    new = not os.path.exists(man)
    with open(man, "a", newline="") as f:
        m = csv.writer(f, lineterminator="\n")
        if new:
            m.writerow(MANIFEST)
        m.writerow([day, len(got), rows, " ".join(sorted(set(tickers) - set(got))),
                    hashlib.sha256(blob).hexdigest(), now.isoformat(timespec="seconds")])
    return rows


def run(out: str, tickers, days: int, now: datetime, holidays, fetch=fetch) -> dict:
    """{"written": [dates], "waiting": [dates]}."""
    today = now.astimezone(NY).date()
    due = due_days(out, today, days, holidays)
    res = {"written": [], "waiting": []}
    while due:
        chunk = [d for d in due if (d - due[0]).days < CHUNK_DAYS]
        due = due[len(chunk):]
        got = fetch(tickers, chunk[0], chunk[-1] + timedelta(days=1))
        for d in chunk:
            day = got.get(d, {})
            if ready(day, tickers, d, today):
                n = write_day(out, d, day, tickers, now)
                res["written"].append(str(d))
                print(f"{d}: {len(day)} of {len(tickers)} tickers, {n} bars")
            else:
                res["waiting"].append(str(d))
                print(f"{d}: {len(day)} of {len(tickers)} tickers, not written")
    return res


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", required=True)
    ap.add_argument("--days", type=int, default=7)
    a = ap.parse_args(argv)
    if not os.path.isdir(a.out):
        sys.exit("--out must be an existing folder")
    from knowledge_loader import get_all_tickers
    from market_calendar import NYSE_HOLIDAYS
    tickers = sorted(set(get_all_tickers()) | set(BENCHMARKS))
    run(a.out, tickers, a.days, datetime.now(timezone.utc), NYSE_HOLIDAYS)
    return 0


if __name__ == "__main__":
    sys.exit(main())
