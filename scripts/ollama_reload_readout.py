"""Ollama model loads per day, from journalctl -u ollama (engineering
diagnostic for the keep-warm task, tasks.ollama_keep_warm; read-only).

For each ET date and window (default 05:00-19:00) it counts:
  loads             "starting llama-server" lines (one per load; the
                    "started in N seconds" line is logged twice per load)
  load_s            the sum of each load's first "started in N seconds"
  auto_ctx_loads    loads whose request set no num_ctx (ollama's WARN
                    "requested context size too large" with num_ctx=262144,
                    its automatic VRAM-tier default, right before the load)
  gap_s             per load, seconds since the last /api/generate request
                    finished before it (GIN line): >= 300 s means the model
                    had expired at the server's default 5-min keep_alive;
                    shorter means it was reloaded for another reason
  model             loads by model blob (sha256 prefix)

    /home/luke-puzenski/Desktop/trading_bot/venv/bin/python \\
        scripts/ollama_reload_readout.py --days 2026-11-20 2026-11-23 2026-11-24 [--window 05:00-19:00]

Reads only (journalctl output). Times, counts and seconds only.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
from datetime import date, datetime, time, timedelta
from statistics import median
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
EXPIRY_S = 300            # ollama's default keep_alive (OLLAMA_KEEP_ALIVE unset)

_TS = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d[+-]\d\d:\d\d)")
_START = re.compile(r'msg="starting llama-server".*?sha256-([0-9a-f]{12})')
_STARTED = re.compile(r"llama-server started in ([0-9.]+) seconds")
_AUTO = re.compile(r"requested context size too large for model\" num_ctx=(\d+)")
_GIN_GEN = re.compile(r'\[GIN\].*\|\s*(\d+)\s*\|\s*([0-9.]+)(µs|ms|s|m\d+(?:\.\d+)?s|h\d+m\d+s)?\s*\|.*POST\s+"/api/generate"')


def _secs(num: str, unit: str | None) -> float:
    """A GIN latency ("1m30s", "4m40s", "92.6µs", "1.8ms", "12.3s") in seconds."""
    raw = num + (unit or "")
    m = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m(?!s))?([0-9.]+)?(µs|ms|s)?", raw)
    if not m:
        return 0.0
    h, mi, v, u = m.groups()
    s = float(v or 0) * {"µs": 1e-6, "ms": 1e-3, "s": 1.0, None: 1.0}[u]
    return s + 60 * int(mi or 0) + 3600 * int(h or 0)


def parse(lines) -> list[dict]:
    """Loads, in order: {"at", "model", "load_s", "auto_ctx", "gap_s"}."""
    loads, last_gen_end, pending_auto = [], None, None
    for line in lines:
        m = _TS.match(line)
        if not m:
            continue
        at = datetime.fromisoformat(m.group(1))
        g = _GIN_GEN.search(line)
        if g:
            last_gen_end = at
            continue
        a = _AUTO.search(line)
        if a:
            pending_auto = (at, int(a.group(1)))
            continue
        s = _START.search(line)
        if s:
            auto = pending_auto is not None and (at - pending_auto[0]).total_seconds() <= 2
            loads.append({"at": at, "model": s.group(1), "load_s": None, "auto_ctx": auto,
                          "gap_s": (round((at - last_gen_end).total_seconds(), 1)
                                    if last_gen_end is not None else None)})
            pending_auto = None
            continue
        d = _STARTED.search(line)
        if d and loads and loads[-1]["load_s"] is None:
            loads[-1]["load_s"] = float(d.group(1))
    return loads


def summarise(loads: list[dict]) -> dict:
    gaps = [x["gap_s"] for x in loads if x["gap_s"] is not None]
    models: dict = {}
    for x in loads:
        models[x["model"]] = models.get(x["model"], 0) + 1
    return {"loads": len(loads),
            "load_s": round(sum(x["load_s"] or 0 for x in loads), 1),
            "auto_ctx_loads": sum(1 for x in loads if x["auto_ctx"]),
            "after_expiry": sum(1 for g in gaps if g >= EXPIRY_S),
            "before_expiry": sum(1 for g in gaps if g < EXPIRY_S),
            "median_gap_s": round(median(gaps), 1) if gaps else None,
            "models": models}


def window(day: date, spec: str) -> tuple[datetime, datetime]:
    a, b = spec.split("-")
    start = datetime.combine(day, time.fromisoformat(a), tzinfo=NY)
    end = datetime.combine(day, time.fromisoformat(b), tzinfo=NY)
    return start, end


def journal(since: datetime, until: datetime) -> list[str]:
    out = subprocess.run(["journalctl", "-u", "ollama", "--no-pager", "-o", "short-iso",
                          "--since", since.strftime("%Y-%m-%d %H:%M:%S"),
                          "--until", until.strftime("%Y-%m-%d %H:%M:%S")],
                         capture_output=True, text=True, timeout=120)
    return [_iso(line) for line in out.stdout.splitlines()]


def _iso(line: str) -> str:
    """short-iso lines start "2026-11-24T09:30:49-0500 host ..." on some
    systemd versions: normalise the offset to "-05:00"."""
    return re.sub(r"^(\S+T\d\d:\d\d:\d\d)([+-]\d\d)(\d\d)\b", r"\1\2:\3", line)


def readout(days: list[date], spec: str, fetch=journal) -> str:
    rows = ["| ET date | window | loads | load s | auto-ctx loads | after expiry (gap >= 300 s) | "
            "before expiry | median gap s | models |", "|---|---|---|---|---|---|---|---|---|"]
    for d in days:
        start, end = window(d, spec)
        # from an hour earlier, so the first load's gap sees the last request before the window
        loads = [x for x in parse(fetch(start - timedelta(hours=1), end)) if start <= x["at"] < end]
        s = summarise(loads)
        rows.append(f"| {d} | {spec} | {s['loads']} | {s['load_s']} | {s['auto_ctx_loads']} | "
                    f"{s['after_expiry']} | {s['before_expiry']} | {s['median_gap_s']} | "
                    + ", ".join(f"{k} x{v}" for k, v in sorted(s["models"].items())) + " |")
    return "\n".join(rows) + "\n"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", nargs="+", required=True, help="ET dates, YYYY-MM-DD")
    ap.add_argument("--window", default="05:00-19:00")
    args = ap.parse_args()
    print(readout([date.fromisoformat(d) for d in args.days], args.window), end="")


if __name__ == "__main__":
    sys.exit(main())
