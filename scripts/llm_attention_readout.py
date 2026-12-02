"""LLM attention readout (audit #7): per ET session, how the single 72B
analyst lane was shared between tickers, from the analyst provenance already
recorded. Engineering readout, read-only; one trading_env (default live).

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \\
        scripts/llm_attention_readout.py [--since 2026-11-17] [--env live]

Calls: signals rows whose provenance.llm_call is an object. One analyst call
can write more than one row (a verdict plus a route or shadow row), so rows
with the same ticker, trigger.llm_started_at and llm_call.total_duration are
one call. Per call:
  start   trigger.llm_started_at (rows without it: row time minus duration);
  minutes llm_call.total_duration (Ollama, ns), the model's time only;
  wait    trigger.llm_queue_wait_s, enqueue to start.
The lane runs one task at a time (process_manager: single concurrency), so a
call holds it from start to start + duration. Per session (ET date of start):
  per ticker: calls, LLM minutes and their share, minutes before 09:30 ET;
  per ticker, while it held the lane: the calls of other tickers whose wait
    overlapped its holds, their queue wait (median / p90) and the minutes of
    waiting that overlapped;
  calls that waited more than 10 / 30 / 60 min.
Other tasks on the lane that write no llm_call aren't seen. No thresholds or
caps here: those are Luke's. One READ ONLY transaction, rolled back; port
6543 only."""
import argparse
import math
import os
import sys
from collections import defaultdict
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

READ_PORT = 6543
ET = ZoneInfo("America/New_York")
WAIT_MARKS_MIN = (10, 30, 60)


def _ts(v):
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v))
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def calls(rows) -> list[dict]:
    """rows: (ticker, row_time, trigger, llm_call). One dict per analyst
    call: ticker, start, end, dur_s, wait_s (None when not recorded),
    enqueued, start_from_row (True when the start is row time minus
    duration). Calls without a duration are dropped."""
    seen, out = set(), []
    for ticker, row_ts, trig, llm in rows:
        if not isinstance(llm, dict):
            continue
        dur_ns = _num(llm.get("total_duration"))
        if not dur_ns or dur_ns <= 0:
            continue
        trig = trig if isinstance(trig, dict) else {}
        started = _ts(trig.get("llm_started_at"))
        key = (str(ticker).upper(), trig.get("llm_started_at"), llm.get("total_duration"))
        if started is None:
            key = key + (str(row_ts),)
        if key in seen:
            continue
        seen.add(key)
        dur_s = dur_ns / 1e9
        from_row = started is None
        if from_row:
            end = _ts(row_ts)
            if end is None:
                continue
            started = end - timedelta(seconds=dur_s)
        wait = _num(trig.get("llm_queue_wait_s"))
        enq = _ts(trig.get("llm_enqueued_at"))
        if wait is None and enq is not None and not from_row:
            wait = (started - enq).total_seconds()
        if enq is None and wait is not None:
            enq = started - timedelta(seconds=wait)
        out.append({"ticker": str(ticker).upper(), "start": started,
                    "end": started + timedelta(seconds=dur_s), "dur_s": dur_s,
                    "wait_s": wait, "enqueued": enq, "start_from_row": from_row})
    out.sort(key=lambda c: c["start"])
    return out


def _pctl(xs, p):
    """Nearest-rank percentile; None for no values."""
    if not xs:
        return None
    s = sorted(xs)
    return s[max(0, math.ceil(p * len(s)) - 1)]


def _overlap_s(a0, a1, b0, b1) -> float:
    return max(0.0, (min(a1, b1) - max(a0, b0)).total_seconds())


def session_stats(cs: list[dict]) -> dict:
    """One session's calls -> per-ticker and wait counts."""
    tot_s = sum(c["dur_s"] for c in cs)
    per = defaultdict(lambda: {"calls": 0, "llm_s": 0.0, "pre_open_s": 0.0})
    for c in cs:
        t = per[c["ticker"]]
        t["calls"] += 1
        t["llm_s"] += c["dur_s"]
        open_ = datetime.combine(c["start"].astimezone(ET).date(), time(9, 30), ET)
        t["pre_open_s"] += _overlap_s(c["start"], c["end"], c["start"] - timedelta(days=1), open_)
    waiting = [c for c in cs if c["wait_s"] is not None and c["enqueued"] is not None]
    for tk, t in per.items():
        holds = [(c["start"], c["end"]) for c in cs if c["ticker"] == tk]
        blocked, overlap = [], 0.0
        for w in waiting:
            if w["ticker"] == tk:
                continue
            o = sum(_overlap_s(w["enqueued"], w["start"], h0, h1) for h0, h1 in holds)
            if o > 0:
                blocked.append(w["wait_s"])
                overlap += o
        t["share"] = t["llm_s"] / tot_s if tot_s else 0.0
        t["others_blocked"] = len(blocked)
        t["others_wait_med_s"] = _pctl(blocked, 0.5)
        t["others_wait_p90_s"] = _pctl(blocked, 0.9)
        t["others_overlap_s"] = overlap
    waits = [c["wait_s"] for c in cs if c["wait_s"] is not None]
    return {"calls": len(cs), "llm_s": tot_s, "per_ticker": dict(per),
            "with_wait": len(waits), "no_wait": len(cs) - len(waits),
            "start_from_row": sum(c["start_from_row"] for c in cs),
            "wait_med_s": _pctl(waits, 0.5), "wait_p90_s": _pctl(waits, 0.9),
            "waited_over": {m: sum(w > m * 60 for w in waits) for m in WAIT_MARKS_MIN}}


def by_session(cs: list[dict]) -> dict:
    groups = defaultdict(list)
    for c in cs:
        groups[c["start"].astimezone(ET).date().isoformat()].append(c)
    return {d: session_stats(g) for d, g in sorted(groups.items())}


def _m(s):
    return "-" if s is None else f"{s / 60:.1f}"


def readout(sessions: dict) -> str:
    lines = []
    for d, s in sessions.items():
        over = ", ".join(f">{m} min: {s['waited_over'][m]}" for m in WAIT_MARKS_MIN)
        lines += [f"## {d}", "",
                  f"{s['calls']} calls, {_m(s['llm_s'])} LLM min. Queue wait (min) median "
                  f"{_m(s['wait_med_s'])}, p90 {_m(s['wait_p90_s'])}, over {s['with_wait']} calls "
                  f"with a wait ({s['no_wait']} without). Waited {over}.", "",
                  "| ticker | calls | LLM min | share | min before 09:30 | others waiting behind it "
                  "| their wait med (min) | their wait p90 (min) | overlapped wait (min) |",
                  "|---|---|---|---|---|---|---|---|---|"]
        rows = sorted(s["per_ticker"].items(), key=lambda kv: (-kv[1]["llm_s"], kv[0]))
        for tk, t in rows:
            lines.append(f"| {tk} | {t['calls']} | {_m(t['llm_s'])} | {100 * t['share']:.0f}% "
                         f"| {_m(t['pre_open_s'])} | {t['others_blocked']} "
                         f"| {_m(t['others_wait_med_s'])} | {_m(t['others_wait_p90_s'])} "
                         f"| {_m(t['others_overlap_s'])} |")
        if s["start_from_row"]:
            lines.append(f"\n{s['start_from_row']} call(s) had no llm_started_at; "
                         f"their start is row time minus duration.")
        lines.append("")
    lines.append("LLM min: Ollama total_duration. Others waiting behind it: calls of other tickers "
                 "whose queue wait overlapped this ticker's calls; overlapped wait sums those "
                 "overlaps. Facts only; any cap or threshold is a research choice (Luke).")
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
                "SELECT symbol, timestamp, provenance->'trigger', provenance->'llm_call' "
                "FROM signals WHERE trading_env = %s AND timestamp >= %s "
                "AND jsonb_typeof(provenance->'llm_call') = 'object' ORDER BY timestamp",
                (env, (datetime.combine(since, time(0), ET) - timedelta(hours=1)).isoformat()))
            return cur.fetchall()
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
    sessions = {d: s for d, s in by_session(calls(_fetch(a.since, a.env))).items()
                if d >= a.since.isoformat()}
    print(f"LLM attention readout, {a.env}, ET sessions from {a.since}\n")
    print(readout(sessions))
    return 0


if __name__ == "__main__":
    sys.exit(main())
