"""Scan forward readout: the returns after the names both scans scored
(audit 2026-12-07 13:23 #3; proposed 11-07 01:08 #3/#4/#9). Engineering
diagnostic, not a study analysis. Sections:

  daily_scan      scanner_candidates rows (agents/scanner.run_scan, one per
                  watchlist name per scan), grouped three ways: by stored
                  priority (HIGH / MEDIUM / LOW / PASS); by 10-point
                  composite band; and by the side of the regime threshold
                  the row fell on (regime_detail.threshold, written since
                  2026-10-30; "threshold not recorded" before that).
  candidate_scan  watchlist_candidates rows (agents/candidate_scanner, every
                  S&P 500 name off the watchlist with movement >= 15),
                  grouped by 10-point composite band, and by shortlist
                  status: returned (the candidate_scan_funnel row's
                  returned_tickers, written from 2026-12-14, the first
                  Monday scan after the 12-07 deploy), above the scan's
                  threshold but not returned, below it; scans whose
                  funnel row has no returned list say "returned not
                  recorded" and split on the threshold only. The threshold
                  is the funnel row's own (never assumed here).

The forward returns are forward_readout's own (collect, readout): one row
per name per session 0 within each group, 5 / 10 / 20 sessions on the
name's cached bars (price_history), raw and minus SPY over the same dates.
Each table says "definition: forward_readout default; Luke to confirm".
No metric, threshold or comparison is chosen here, and which number decides
anything is not this script's. Rows of one scan day move together, so a few
days can look like a pattern.

scanner_candidates and watchlist_candidates have no env column: every row
is read; funnel activity rows are kept for this env where the row names
one. Counts and percentages only: no prices, share counts or account
values.

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \\
        /home/luke-puzenski/trading_bot/scripts/scan_forward_readout.py \\
        [--since 2026-10-01] [--out FILE]

Read-only: one transaction opened READ ONLY with a statement timeout, then
rolled back.
"""
from __future__ import annotations

import argparse
import importlib.util
import os
import subprocess
import sys
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
STATEMENT_TIMEOUT_MS = 20000
PRIORITIES = ("HIGH", "MEDIUM", "LOW", "PASS")
DEFINITION_NOTE = ("definition: forward_readout default (5 / 10 / 20 sessions after session 0, "
                   "x = minus SPY over the same dates); Luke to confirm.")
NOISE_NOTE = ("Rows of one scan day share the market's move; a few scan days can look like "
              "a pattern.")

_FR = None


def _fr():
    """scripts/forward_readout.py, loaded once (scripts/ is not a package)."""
    global _FR
    if _FR is None:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "forward_readout.py")
        spec = importlib.util.spec_from_file_location("helios_forward_readout", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        _FR = mod
    return _FR


def _as_dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and f not in (float("inf"), float("-inf")) else None


def _ny_date(ts) -> date | None:
    if not isinstance(ts, datetime):
        return None
    return (ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)).astimezone(NY).date()


def band(score) -> str:
    """'composite 060-069'; zero-padded so the readout's sorted rows read in
    order. 'composite not recorded' for a missing or non-numeric score."""
    s = _num(score)
    if s is None:
        return "composite not recorded"
    lo = int(s // 10) * 10
    return f"composite {lo:03d}-{lo + 9:03d}"


def threshold_side(score, threshold) -> str:
    s, t = _num(score), _num(threshold)
    if t is None:
        return "threshold not recorded"
    if s is None:
        return "composite not recorded"
    return "at or above threshold" if s >= t else "below threshold"


def _forward(rows, bars, since: date, env: str, head: str) -> str:
    """rows: (symbol, label, ts). forward_readout's table, its header
    dropped, and the definition line."""
    fr = _fr()
    groups = fr.collect([(s, label, ts, None) for s, label, ts in rows], bars,
                        label_fn=lambda kind, _d: kind)
    table = fr.readout(groups, since, env, head).splitlines()
    start = next((i for i, line in enumerate(table) if line.startswith("| group")), 0)
    end = next((i for i, line in enumerate(table) if line.startswith("Small groups")), len(table))
    return "\n".join(table[start:end]).rstrip() + "\n\n" + DEFINITION_NOTE + "\n"


# ---------------------------------------------------------------- sections

def section_daily_scan(scan_rows, bars, since, env, head) -> str:
    """scan_rows: (ticker, ts, composite, priority, threshold)."""
    if not scan_rows:
        return "No scanner_candidates rows in the window.\n"
    days = {_ny_date(ts) for _t, ts, *_ in scan_rows} - {None}
    pr = Counter((p or "not recorded") for _t, _ts, _c, p, _th in scan_rows)
    th = sum(1 for *_x, t in scan_rows if _num(t) is not None)
    lines = [f"Rows: {len(scan_rows)} over {len(days)} scan days; threshold recorded on {th}.",
             "", "| priority | rows |", "|---|---|"]
    for p in (*PRIORITIES, *sorted(set(pr) - set(PRIORITIES))):
        if pr[p]:
            lines.append(f"| {p} | {pr[p]} |")
    out = "\n".join(lines) + "\n"
    out += "\n### By priority\n\n" + _forward(
        [(t, f"priority {p or 'not recorded'}", ts) for t, ts, _c, p, _th in scan_rows],
        bars, since, env, head)
    out += "\n### By composite band\n\n" + _forward(
        [(t, band(c), ts) for t, ts, c, _p, _th in scan_rows], bars, since, env, head)
    out += "\n### By regime threshold side\n\n" + _forward(
        [(t, threshold_side(c, th_), ts) for t, ts, c, _p, th_ in scan_rows],
        bars, since, env, head)
    return out


def _funnel_by_day(funnels, env: str) -> dict:
    """NY date -> the day's last candidate_scan_funnel extra for this env."""
    out = {}
    for ts, extra in sorted(funnels, key=lambda r: r[0]):
        e = _as_dict(extra)
        if e.get("env") not in (None, env):
            continue
        d = _ny_date(ts)
        if d is not None:
            out[d] = e
    return out


def shortlist_label(ticker, score, funnel: dict | None) -> str:
    f = _as_dict(funnel)
    side = threshold_side(score, f.get("threshold"))
    returned = f.get("returned_tickers")
    if not isinstance(returned, list):
        if side in ("at or above threshold", "below threshold"):
            return f"{side} (returned not recorded)"
        return side
    if ticker in returned:
        return "returned"
    return "above threshold, not returned" if side == "at or above threshold" else side


def section_candidate_scan(cand_rows, funnels, bars, since, env, head) -> str:
    """cand_rows: (ticker, scanned_at, composite). funnels: (ts, extra)."""
    if not cand_rows:
        return "No watchlist_candidates rows in the window.\n"
    by_day = _funnel_by_day(funnels, env)
    days = sorted({_ny_date(ts) for _t, ts, _c in cand_rows} - {None})
    with_returned = sum(1 for d in days if isinstance(by_day.get(d, {}).get("returned_tickers"), list))
    labelled = [(t, shortlist_label(t, c, by_day.get(_ny_date(ts))), ts) for t, ts, c in cand_rows]
    cnt = Counter(lbl for _t, lbl, _ts in labelled)
    lines = [f"Rows: {len(cand_rows)} over {len(days)} scan days; funnel row with a returned "
             f"list on {with_returned} of them.", "", "| shortlist status | rows |", "|---|---|"]
    lines += [f"| {k} | {cnt[k]} |" for k in sorted(cnt)]
    out = "\n".join(lines) + "\n"
    out += "\n### By shortlist status\n\n" + _forward(labelled, bars, since, env, head)
    out += "\n### By composite band\n\n" + _forward(
        [(t, band(c), ts) for t, ts, c in cand_rows], bars, since, env, head)
    return out


# ---------------------------------------------------------------- build

def build(data: dict, since: date, env: str, head: str, now: datetime | None = None) -> str:
    now = now or datetime.now(timezone.utc)
    bars = data.get("bars") or {}
    makers = (
        ("Daily scan (scanner_candidates)",
         lambda: section_daily_scan(data.get("scans") or [], bars, since, env, head)),
        ("Candidate scan (watchlist_candidates)",
         lambda: section_candidate_scan(data.get("candidates") or [], data.get("funnels") or [],
                                        bars, since, env, head)),
    )
    parts = [f"# Scan forward readout ({env}, rows since {since})", "",
             f"Generated {now.astimezone(NY):%Y-%m-%d %H:%M} ET at code {head}. Engineering "
             "diagnostic, not a study result. Counts and percentages only. " + NOISE_NOTE, ""]
    for title, fn in makers:
        try:
            body = fn()
        except Exception as e:
            body = f"section failed: {type(e).__name__}\n"
        parts += [f"## {title}", "", body.rstrip(), ""]
    return "\n".join(parts).rstrip() + "\n"


def _fetch(since: date, env: str) -> dict:
    import db
    start = datetime.combine(since, time(0), tzinfo=NY)
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute(f"SET LOCAL statement_timeout = {int(STATEMENT_TIMEOUT_MS)}")
            cur.execute("SELECT column_name FROM information_schema.columns "
                        "WHERE table_name = 'scanner_candidates' AND column_name = 'regime_detail'")
            th_col = "regime_detail->>'threshold'" if cur.fetchone() else "NULL"
            cur.execute(f"SELECT ticker, timestamp, composite_score, priority, {th_col} "
                        "FROM scanner_candidates WHERE timestamp >= %s", (start,))
            scans = cur.fetchall()
            cur.execute("SELECT ticker, scanned_at, composite_score FROM watchlist_candidates "
                        "WHERE scanned_at >= %s", (start,))
            candidates = cur.fetchall()
            cur.execute("SELECT ts, extra_json FROM activity_feed WHERE ts >= %s "
                        "AND stage = 'candidate_scan_funnel'", (start,))
            funnels = cur.fetchall()
            tickers = {r[0] for r in scans} | {r[0] for r in candidates} | {_fr().BENCHMARK}
            cur.execute("SELECT ticker, date, close FROM price_history WHERE ticker = ANY(%s) "
                        "AND date >= %s", (sorted(t for t in tickers if t), since - timedelta(days=7)))
            bars: dict = {}
            for t, d, c in cur.fetchall():
                bars.setdefault(t, []).append((d, c))
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        db._put_conn(conn)
    return {"scans": scans, "candidates": candidates, "funnels": funnels, "bars": bars}


def _git_head() -> str:
    try:
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        return subprocess.run(["git", "-C", root, "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, timeout=10).stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--since", help="YYYY-MM-DD, New York date (default 12 weeks ago)")
    ap.add_argument("--out", help="write the markdown here instead of stdout")
    a = ap.parse_args(argv)
    since = (date.fromisoformat(a.since) if a.since
             else datetime.now(NY).date() - timedelta(weeks=12))
    # db and config from the working directory (the live clone), as the
    # other readouts run: env -C ~/Desktop/trading_bot.
    sys.path.insert(0, os.getcwd())
    from config import TRADING_ENV
    text = build(_fetch(since, TRADING_ENV), since, TRADING_ENV, _git_head())
    if a.out:
        with open(a.out, "w") as f:
            f.write(text)
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
