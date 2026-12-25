"""Once-a-day research records. tasks.record_daily_snapshots runs two:

  tradeable   scripts/sizing_dryrun.py --csv: for each watchlist name, whether
              the account could have bought it that day at conviction 7, and a
              reason category. One row per ticker in DAILY_TRADEABLE_CSV.
  nonfinite   scripts/nonfinite_bars_daily.py --out: one line per day in
              DAILY_NONFINITE_LOG naming price_history bars with a NaN or
              infinite price.

tasks.record_minute_bars runs a third, scripts/minute_bars_daily.py --out:
one file of one-minute prices per finished trading day in MINUTE_BARS_DIR
(no database read; Yahoo keeps these for about 30 days).

Each script runs in its own process: sizing_dryrun patches db, alerts, ibkr
and risk_manager while it runs, which must never happen inside a live worker.
The first two are read-only on the database (transaction pooler, port 6543), open no
broker connection and send nothing.

A day already in the file is not run again. A missed day stays missing: the
record describes the account and prices at run time, so it can't be rebuilt.
A missing output folder means this machine doesn't keep the records; it is
never created.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time
from datetime import date
from pathlib import Path

REPO = Path(__file__).resolve().parent
TIMEOUT_S = 240
_ERROR_CLASS = re.compile(r"^(?:\w+\.)*(\w*(?:Error|Exception|Timeout|Interrupt|Exit))\b")


def tradeable_rows(path: Path, day: date) -> int:
    """Rows for `day` in the tradeable CSV (its first column is the date)."""
    if not path.exists():
        return 0
    prefix = f"{day.isoformat()},"
    with open(path, encoding="utf-8") as f:
        return sum(1 for ln in f if ln.startswith(prefix))


def nonfinite_lines(path: Path, day: date) -> int:
    """Lines for `day` that hold a reading (a SKIP line is not one)."""
    if not path.exists():
        return 0
    prefix = f"nonfinite_bars {day.isoformat()} "
    with open(path, encoding="utf-8") as f:
        return sum(1 for ln in f if ln.startswith(prefix) and " ET SKIP:" not in ln)


def _error_class(stderr: str) -> str:
    """The exception's class name from a traceback, never its message (a
    database error can quote the host or a query)."""
    for ln in reversed((stderr or "").strip().splitlines()):
        m = _ERROR_CLASS.match(ln.strip())
        if m:
            return m.group(1)
    return ""


def _run(script: str, args: list[str], run=subprocess.run) -> tuple[int | None, str]:
    """(exit code, error class); the code is None on a timeout."""
    env = {**os.environ, "SUPABASE_PORT": "6543"}
    try:
        r = run([sys.executable, str(REPO / "scripts" / script), *args], cwd=str(REPO), env=env,
                capture_output=True, text=True, timeout=TIMEOUT_S)
    except subprocess.TimeoutExpired:
        return None, "TimeoutExpired"
    return r.returncode, _error_class(r.stderr) if r.returncode else ""


def record(name: str, script: str, flag: str, path: str, count, day: date,
           run=subprocess.run) -> dict:
    """Run one record if `day` isn't in its file yet. status: recorded,
    present (already there), no_folder, or failed (nothing was added)."""
    out = Path(os.path.expanduser(path))
    res = {"record": name, "day": day.isoformat(), "rows": 0, "rc": None, "error": "", "seconds": 0.0}
    if not path or not out.parent.is_dir():
        return {**res, "status": "no_folder"}
    before = count(out, day)
    if before:
        return {**res, "status": "present", "rows": before}
    t0 = time.monotonic()
    rc, err = _run(script, [flag, str(out)], run)
    rows = count(out, day)
    return {**res, "status": "recorded" if rows else "failed", "rows": rows, "rc": rc,
            "error": err, "seconds": round(time.monotonic() - t0, 1)}


def run_minute_bars(folder: str, run=subprocess.run) -> dict:
    """Archive the finished trading days that have no file yet. status:
    recorded (new files, named in "days"), current (nothing to add),
    no_folder, or failed."""
    out = Path(os.path.expanduser(folder))
    res = {"record": "minute_bars", "days": [], "rc": None, "error": "", "seconds": 0.0}
    if not folder or not out.is_dir():
        return {**res, "status": "no_folder"}
    before = {p.name for p in out.glob("*.csv.gz")}
    t0 = time.monotonic()
    rc, err = _run("minute_bars_daily.py", ["--out", str(out)], run)
    new = sorted(p.name[:10] for p in out.glob("*.csv.gz") if p.name not in before)
    return {**res, "status": "failed" if rc != 0 else "recorded" if new else "current",
            "days": new, "rc": rc, "error": err, "seconds": round(time.monotonic() - t0, 1)}


def run_all(day: date, tradeable_csv: str, nonfinite_log: str, run=subprocess.run) -> list[dict]:
    return [
        record("tradeable", "sizing_dryrun.py", "--csv", tradeable_csv, tradeable_rows, day, run),
        record("nonfinite", "nonfinite_bars_daily.py", "--out", nonfinite_log, nonfinite_lines, day, run),
    ]
