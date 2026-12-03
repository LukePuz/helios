"""Record only (roadmap 04eh, audit 2026-11-24-1456 #5): the stale-catalyst
streak of a held position.

An Accelerator/Moonshot HOLD whose catalyst has no computable rate (no date,
"ongoing", no expected return) or a rate under
MIN_EXPECTED_RETURN_PCT_PER_WEEK is flagged catalyst_stale in
analyst._analyze_inner ("flagged, not auto-downgraded"). The flag reaches
only the thesis snapshot (crew._capture_latest_thesis) and the log line; the
verdict row kept no trace of it (its reasoning is cut at 500 characters
before the "[STALE CATALYST ON HOLD" suffix). So nothing counted how long a
held position had carried it.

stale_catalyst_streak_record runs after the 72B reply (nothing is read in
front of the call), on a held name's verdict, and is stored as
decision.stale_catalyst_streak on the verdict row. It records this verdict's
flag and, when the flag is set, the run of consecutive flagged verdicts for
the position back to its entry (position_stops.opened_at) or to the last
verdict that wasn't flagged: verdicts, ET sessions, the first flag's time.
A prior row's flag is its own record's catalyst_stale when it has one, else
derived from the row (derive_flag: the same rule on the stored reply, the
bucket and the row time). Nothing reads it back: the prompt, brief, routing
and gates are unchanged; a time stop or a brief line is Luke's. Never
raises.
"""
from __future__ import annotations

import logging
import math
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

NY = ZoneInfo("America/New_York")
VERSION = 1
_BUCKETS = ("Accelerator", "Moonshot")
MAX_ROWS = 200                          # prior verdict rows read, newest first
LOOKBACK_DAYS = 30                      # without a stop row (no entry time)
SELL_ACTIONS = ("TRIM", "EXIT", "SELL")  # not read: the route follows the row write


def _finite(v) -> float | None:
    """analyst._optional_float's reading of a reply value: a bool, a
    non-number or a non-finite value is None."""
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError, OverflowError):
        return None
    return f if math.isfinite(f) else None


def derive_flag(action, bucket, catalyst_date, expected_return, return_malformed,
                malformed_fields, at: datetime) -> bool | None:
    """The catalyst_stale rule of analyst._analyze_inner, re-run on a stored
    verdict row: the final action, the sizing bucket
    (provenance.plan.sizing_bucket), the reply's catalyst.date and
    expected_return_pct (decision.model_output), decision.return_malformed
    and decision.malformed_fields, and the row's time as the rule's "now".
    None when it can't be told: a malformed catalyst, no bucket on a HOLD,
    or an Accelerator/Moonshot WATCH with a malformed expected return (the
    live flag is None when that WATCH came from an OPEN/ADD the malformed
    rule lowered, False when the model said WATCH; the row can't tell them
    apart). Uses the live helpers and threshold as this code loads them. Pure."""
    from agents import analyst
    if malformed_fields:
        return None
    if action != "HOLD":
        return None if (return_malformed and bucket in _BUCKETS and action == "WATCH") else False
    if bucket is None:
        return None
    if bucket not in _BUCKETS:
        return False
    if catalyst_date is not None and not isinstance(catalyst_date, str):
        return None
    weeks = analyst.compute_weeks_to_catalyst(catalyst_date, as_of=at)
    per_week = analyst.expected_return_per_week(
        None if return_malformed else _finite(expected_return), weeks)
    return per_week is None or per_week < analyst.MIN_EXPECTED_RETURN_PCT_PER_WEEK


def row_flag(row: dict) -> tuple[bool | None, str]:
    """(flag, basis) of a prior verdict row: "recorded" from its own
    stale_catalyst_streak record, else "derived" (derive_flag). Pure."""
    rec = row.get("rec")
    if isinstance(rec, dict) and "catalyst_stale" in rec and "error" not in rec:
        f = rec.get("catalyst_stale")
        return (f if isinstance(f, bool) else None), "recorded"
    return derive_flag(row.get("action"), row.get("bucket"), row.get("catalyst_date"),
                       row.get("expected_return"), row.get("return_malformed"),
                       row.get("malformed_fields"), row["ts"]), "derived"


def _session(ts: datetime) -> str:
    return ts.astimezone(NY).date().isoformat()


def streak(current, now: datetime, prior: list[dict], complete: bool = True) -> dict:
    """The run of flagged verdicts ending with the current one. prior: the
    position's earlier verdict rows, newest first. complete: prior reaches
    back to the entry (False when the row cap cut it). Keys: verdicts,
    sessions (ET dates), first_flag_at / first_flag_session, stopped_by
    ("current_not_stale", "current_unknown", "non_stale_verdict",
    "unknown_verdict", "entry", "row_limit"), derived_rows (flags in the run
    derived, not recorded), and over the whole span read: verdicts_read,
    flagged_read, unknown_read. Pure."""
    flags = [row_flag(r) for r in prior]
    out = {"verdicts": 0, "sessions": 0, "first_flag_at": None, "first_flag_session": None,
           "stopped_by": None, "derived_rows": 0,
           "verdicts_read": len(prior) + 1,
           "flagged_read": sum(f is True for f, _ in flags) + (current is True),
           "unknown_read": sum(f is None for f, _ in flags) + (current is None)}
    if current is not True:
        out["stopped_by"] = "current_not_stale" if current is False else "current_unknown"
        return out
    times = [now]
    stopped = "entry" if complete else "row_limit"
    for r, (f, basis) in zip(prior, flags):
        if f is True:
            times.append(r["ts"])
            out["derived_rows"] += basis == "derived"
        elif f is False:
            stopped = "non_stale_verdict"
            break
        else:
            stopped = "unknown_verdict"
            break
    first = min(times)
    out.update(verdicts=len(times), sessions=len({_session(t) for t in times}),
               first_flag_at=first.isoformat(), first_flag_session=_session(first),
               stopped_by=stopped)
    return out


def _read(ticker: str, timeout_ms: int, now: datetime) -> tuple:
    """(entry_at, entry_basis, prior verdict rows newest first, complete).
    One transaction, each statement under a server-side statement timeout,
    rolled back. Writes nothing."""
    import db
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
            cur.execute("SELECT opened_at FROM position_stops WHERE ticker = %s AND trading_env = %s",
                        (ticker, db.TRADING_ENV))
            row = cur.fetchone()
            entry = row[0] if row and row[0] is not None else None
            basis = "position_stops.opened_at" if entry is not None else f"lookback_{LOOKBACK_DAYS}d"
            since = entry if entry is not None else now - timedelta(days=LOOKBACK_DAYS)
            cur.execute(
                "SELECT timestamp, signal, provenance->'plan'->>'sizing_bucket', "
                "decision->'model_output'->'catalyst'->'date', "
                "decision->'model_output'->'expected_return_pct', "
                "decision->>'return_malformed', decision->'malformed_fields', "
                "decision->'stale_catalyst_streak' "
                "FROM signals WHERE symbol = %s AND trading_env = %s AND decision ? 'model_output' "
                "AND timestamp >= %s ORDER BY timestamp DESC LIMIT %s",
                (ticker, db.TRADING_ENV, since, MAX_ROWS))
            rows = [{"ts": ts, "action": a, "bucket": b, "catalyst_date": cd, "expected_return": er,
                     "return_malformed": rm == "true", "malformed_fields": mf, "rec": rec}
                    for ts, a, b, cd, er, rm, mf, rec in cur.fetchall()]
    finally:
        try:
            conn.rollback()
        except Exception:
            pass
        db._put_conn(conn)
    return entry, basis, rows, len(rows) < MAX_ROWS


def stale_catalyst_streak_record(ticker: str, action: str, catalyst_stale, held: bool,
                                 now: datetime | None = None) -> dict | None:
    """decision.stale_catalyst_streak for a held name's verdict (see the
    module note). None when the switch is off or the name isn't held. A
    sell verdict (TRIM/EXIT/SELL) gets {"streak": None, "basis": "sell"}
    and no read, since its route follows the row write. Otherwise the read
    runs only when this verdict is flagged; an unflagged verdict's streak
    is 0 without a read. A failed read gives read "error: <class>"
    and no streak. Never raises."""
    try:
        import config
        if not getattr(config, "STALE_CATALYST_STREAK_ENABLED", False) or not held:
            return None
        now = now or datetime.now(timezone.utc)
        rec = {"version": VERSION, "action": action,
               "catalyst_stale": catalyst_stale if isinstance(catalyst_stale, bool) else None}
        if action in SELL_ACTIONS:
            # A sell routes to the order path next: no read in front of it.
            rec.update(streak=None, basis="sell")
            return rec
        if rec["catalyst_stale"] is not True:
            rec.update(read="skipped_not_stale", entry_at=None, entry_basis=None,
                       **streak(rec["catalyst_stale"], now, []))
            rec.pop("verdicts_read")
            rec.pop("flagged_read")
            rec.pop("unknown_read")
            return rec
        timeout_ms = int(getattr(config, "STALE_CATALYST_STREAK_READ_TIMEOUT_MS", 1000))
        rec["read_timeout_ms"] = timeout_ms
        t0 = time.monotonic()
        try:
            entry, basis, prior, complete = _read(ticker, timeout_ms, now)
        except Exception as e:
            log.warning(f"[{ticker}] stale-catalyst streak read failed (record only): {e}")
            rec.update(read=f"error: {type(e).__name__}",
                       elapsed_ms=round((time.monotonic() - t0) * 1000))
            return rec
        rec.update(read="ok", entry_at=entry.isoformat() if hasattr(entry, "isoformat") else entry,
                   entry_basis=basis, **streak(True, now, prior, complete),
                   elapsed_ms=round((time.monotonic() - t0) * 1000))
        return rec
    except Exception as e:
        log.debug(f"[{ticker}] stale-catalyst streak record failed: {e}")
        return {"version": VERSION, "error": type(e).__name__}
