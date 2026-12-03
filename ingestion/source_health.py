"""Per-source data health (record and report only; roadmap 04e4).

Each poller calls note(source, outcome) once per poll with "ok" (the poll
returned data), "empty" (it ran and returned nothing) or "error" (it
failed). note() only writes a Redis hash, never the DB, with a 0.2 s socket
timeout; after a connection error it skips Redis for _DOWN_BACKOFF_S, so a
Redis outage costs a poller at most one short timeout a minute.

Once a day, tasks.send_daily_digest calls daily_record(): it reads the
hashes, keeps a per-source streak book in system_state
(source_health_<env>), writes one activity row (stage source_health) and
returns the names of the sources dead for SOURCE_HEALTH_DEAD_SESSIONS or
more sessions, for one line in the digest.

Definitions (engineering health, not a study metric):
- a poll is "ok" when it returned data; "empty" when it ran and returned
  nothing; "error" when it failed. EDGAR and insider passes that ran count
  as ok even with no new filings (an empty pass is normal there).
- a source is "dead" for a session (ET date) when it was polled that day and
  no poll was ok. A source not polled that day is not judged and keeps its
  streak.
- dead_sessions is the count of consecutive judged sessions that were dead.
- a poll is "blocked" when the vendor refused it for the plan (Polygon: the
  endpoint is in polygon_stream._ENTITLEMENT_BLOCKED after the call, i.e. a
  403 NOT_AUTHORIZED). It is counted but never judges a session: a date with
  only blocked polls is not judged (the streak is kept), and a source whose
  polls that date were all blocked is never in the digest line.

Polygon and FRED are noted by instrument(), not by an edit in their modules:
ingestion.polygon_stream and ingestion.macro are hashed whole into
brief_template_full_sha, so their source stays as it is. instrument() wraps
polygon_stream._get and macro._fetch_series in the Celery worker's parent at
boot (tasks._instrument_source_health, worker_init), and judges each call by
what it returned: Polygon {} is blocked when the endpoint is entitlement-
blocked after the call, else error (it returns {} only on a failure or a
missing key), anything else ok; FRED [] is empty (a failed fetch also
returns []) unless FRED_API_KEY is missing (error), a non-empty list ok.

Staleness (roadmap 04bd / 04e9; engineering health, not a study metric):
- stale_for_s: seconds since the source's last ok poll. A source with no
  ok poll since capture began (first_poll_at) gets the seconds since then
  instead, marked stale_for_s_lower_bound (it has been stale at least that
  long).
- failing_for_s: while the source's current polls are not ok (consec_not_ok
  above 0), the seconds since the first not-ok poll after its last ok one
  (not_ok_since). A gap with no poll at all (a weekend for a weekday-only
  poller) before that first not-ok poll doesn't count; one inside a not-ok
  streak does.
- stale (past its threshold): failing_for_s at or above the source's
  SOURCE_HEALTH_STALE_AFTER_S (config, per source; engineering defaults).
  A blocked source is never stale: blocked polls leave the streak alone.
  scripts/batch_verify.py WARNs on these; the digest line carries
  stale_for_s for each source it names. No Telegram alert of its own.
- A hash written before not_ok_since / first_poll_at existed gets them at
  its next poll, so the first readings after a deploy are lower bounds.

Late polls (record only; audit 2026-11-27 18:53 #2): daily_record runs at
the weekday 16:15 digest and drops every earlier day's day fields, so polls
after a day's record (16:15-19:00) and on days with no record (weekends)
were never written anywhere. Before it drops them, the row carries
late_polls: per source and earlier day, the day's final counts as the hash
holds them, the counts that day's last record saw (the book's "counted",
written with the book), and late = final - at_record. status: "late" (a
snapshot for that day), "no_snapshot" (none: the day had no record run, the
book was unreadable that run, or the book predates "counted"; late is None,
and every final poll is unrecorded only when the day had no record run) or
"book_unreadable" (this run). Nothing judges, names or alerts on it; dead,
stale and the streak book are computed exactly as before.

Nothing here retries, falls back, or changes what a poller returns. No data
values are stored: outcomes, counts and times only.
"""
import json
import logging
import os
import time
from datetime import datetime, timezone

log = logging.getLogger(__name__)

OK, EMPTY, ERROR, BLOCKED = "ok", "empty", "error", "blocked"
OUTCOMES = (OK, EMPTY, ERROR, BLOCKED)
_JUDGED = (OK, EMPTY, ERROR)
STAGE = "source_health"
_SOCKET_TIMEOUT_S = 0.2
_DOWN_BACKOFF_S = 60.0
_KEY_TTL_S = 21 * 86400
_DAY_FIELD = "day:{day}:{outcome}"

_client = None
_down_until = 0.0


def _enabled() -> bool:
    try:
        from config import SOURCE_HEALTH_RECORD_ENABLED
        return bool(SOURCE_HEALTH_RECORD_ENABLED)
    except Exception:
        return False


def _env() -> str:
    try:
        from config import TRADING_ENV
        return TRADING_ENV
    except Exception:
        return os.getenv("TRADING_ENV", "paper")


def _prefix(env: str | None = None) -> str:
    return f"helios:source_health:{env or _env()}:"


def _et_day(now: datetime) -> str:
    from zoneinfo import ZoneInfo
    return now.astimezone(ZoneInfo("America/New_York")).date().isoformat()


def _redis():
    """This module's own client: 0.2 s socket timeouts. None when redis
    can't be imported."""
    global _client
    if _client is None:
        try:
            import redis
            _client = redis.Redis.from_url(os.getenv("REDIS_URL", "redis://localhost:6379/0"),
                                           socket_timeout=_SOCKET_TIMEOUT_S,
                                           socket_connect_timeout=_SOCKET_TIMEOUT_S,
                                           decode_responses=True)
        except Exception:
            return None
    return _client


def _is_connection_error(e: Exception) -> bool:
    try:
        import redis
        if isinstance(e, (redis.exceptions.ConnectionError, redis.exceptions.TimeoutError)):
            return True
    except Exception:
        pass
    return isinstance(e, (OSError, TimeoutError))


def note(source: str, outcome: str, now: datetime | None = None) -> bool:
    """Record one poll's outcome for source. True when written. Never raises
    and never logs per call (callers may be on hot paths)."""
    global _down_until
    if outcome not in OUTCOMES or not source:
        return False
    try:
        if not _enabled() or time.monotonic() < _down_until:
            return False
        cli = _redis()
        if cli is None:
            return False
        now = now or datetime.now(timezone.utc)
        ts = now.isoformat()
        key = _prefix() + source
        pipe = cli.pipeline(transaction=False)
        pipe.hset(key, mapping={"last_poll_at": ts, "last_outcome": outcome})
        pipe.hsetnx(key, "first_poll_at", ts)            # capture start, kept
        if outcome == OK:
            pipe.hset(key, mapping={"last_ok_at": ts, "consec_empty": 0, "consec_error": 0,
                                    "consec_not_ok": 0})
            pipe.hdel(key, "not_ok_since")
        elif outcome == BLOCKED:
            pipe.hset(key, "last_blocked_at", ts)   # streak counters untouched
        elif outcome == EMPTY:
            pipe.hincrby(key, "consec_empty", 1)
            pipe.hset(key, "consec_error", 0)
            pipe.hincrby(key, "consec_not_ok", 1)
            pipe.hsetnx(key, "not_ok_since", ts)        # the streak's first not-ok poll
        else:
            pipe.hincrby(key, "consec_error", 1)
            pipe.hset(key, mapping={"consec_empty": 0, "last_error_at": ts})
            pipe.hincrby(key, "consec_not_ok", 1)
            pipe.hsetnx(key, "not_ok_since", ts)
        pipe.hincrby(key, _DAY_FIELD.format(day=_et_day(now), outcome=outcome), 1)
        pipe.expire(key, _KEY_TTL_S)
        pipe.execute()
        return True
    except Exception as e:
        if _is_connection_error(e):
            _down_until = time.monotonic() + _DOWN_BACKOFF_S
        return False


def _polygon_source(args, kwargs) -> str:
    endpoint = str(args[0] if args else kwargs.get("endpoint", ""))
    return "polygon_snapshot" if "/snapshot/" in endpoint else "polygon"


def _polygon_outcome(args, kwargs, out) -> str:
    if out:
        return OK
    try:
        from ingestion import polygon_stream
        endpoint = str(args[0] if args else kwargs.get("endpoint", ""))
        if endpoint.rsplit("/", 1)[0] in polygon_stream._ENTITLEMENT_BLOCKED:
            return BLOCKED
    except Exception:
        pass
    return ERROR


def _fred_source(args, kwargs) -> str:
    return f"fred:{args[0] if args else kwargs.get('series_id', '')}"


def _fred_outcome(args, kwargs, out) -> str:
    if out:
        return OK
    try:
        from ingestion import macro
        missing_key = not macro.FRED_API_KEY
    except Exception:
        missing_key = False
    return ERROR if missing_key else EMPTY


def _wrap(fn, source, judge):
    """fn, plus one note() after each call: judged from what it returned, or
    error when fn raised (noted first, then the same exception is re-raised
    unchanged). The return value passes through unchanged."""
    import functools

    @functools.wraps(fn)
    def wrapped(*args, **kwargs):
        try:
            out = fn(*args, **kwargs)
        except Exception:
            try:
                note(source(args, kwargs), ERROR)
            except Exception:
                pass
            raise
        try:
            note(source(args, kwargs), judge(args, kwargs, out))
        except Exception:
            pass
        return out
    wrapped._source_health_wrapped = True
    return wrapped


def instrument() -> list[str]:
    """Wrap polygon_stream._get and macro._fetch_series once (see the module
    note). Returns what it wrapped. Off (SOURCE_HEALTH_RECORD_ENABLED False):
    wraps nothing. Never raises."""
    done = []
    if not _enabled():
        return done
    for mod_name, attr, source, judge in (
            ("ingestion.polygon_stream", "_get", _polygon_source, _polygon_outcome),
            ("ingestion.macro", "_fetch_series", _fred_source, _fred_outcome)):
        try:
            import importlib
            mod = importlib.import_module(mod_name)
            fn = getattr(mod, attr)
            if not getattr(fn, "_source_health_wrapped", False):
                setattr(mod, attr, _wrap(fn, source, judge))
            done.append(f"{mod_name}.{attr}")
        except Exception:
            continue
    return done


def _int(v) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return 0


def _read_hashes(cli, env: str) -> dict:
    out = {}
    prefix = _prefix(env)
    for key in cli.scan_iter(match=prefix + "*", count=200):
        out[key[len(prefix):]] = cli.hgetall(key) or {}
    return out


def stale_after_s(source: str) -> float:
    """The source's staleness threshold in seconds (engineering default):
    SOURCE_HEALTH_STALE_AFTER_S_BY_SOURCE[source], else its longest key
    ending in ":" that source starts with (a family, e.g. "fred:"), else
    SOURCE_HEALTH_STALE_AFTER_S."""
    try:
        import config
        by = dict(getattr(config, "SOURCE_HEALTH_STALE_AFTER_S_BY_SOURCE", {}) or {})
        default = float(getattr(config, "SOURCE_HEALTH_STALE_AFTER_S", 2 * 86400))
    except Exception:
        by, default = {}, 2 * 86400.0
    if source in by:
        return float(by[source])
    fams = [k for k in by if k.endswith(":") and source.startswith(k)]
    return float(by[max(fams, key=len)]) if fams else default


def _secs(now: datetime, iso) -> float | None:
    if not iso:
        return None
    try:
        t = datetime.fromisoformat(str(iso))
        t = t if t.tzinfo else t.replace(tzinfo=timezone.utc)
        return round(max((now - t).total_seconds(), 0.0), 1)
    except (TypeError, ValueError):
        return None


def staleness(source: str, h: dict, now: datetime, last_success_at=None) -> dict:
    """One source's staleness from its hash (see the module note):
    stale_for_s (+ stale_for_s_lower_bound), first_poll_at, not_ok_since,
    failing_for_s, stale_after_s and stale. last_success_at: the book's when
    the hash has none. Times and seconds only."""
    last_ok = h.get("last_ok_at") or last_success_at
    first = h.get("first_poll_at")
    stale_for = _secs(now, last_ok)
    lower = False
    if stale_for is None and first:
        stale_for, lower = _secs(now, first), True
    failing = _int(h.get("consec_not_ok")) > 0
    since = h.get("not_ok_since") if failing else None
    failing_for = _secs(now, since)
    threshold = stale_after_s(source)
    blocked = h.get("last_outcome") == BLOCKED
    return {"stale_for_s": stale_for, "stale_for_s_lower_bound": lower,
            "first_poll_at": first, "not_ok_since": since, "failing_for_s": failing_for,
            "stale_after_s": threshold,
            "stale": bool(not blocked and failing_for is not None and failing_for >= threshold)}


def stale_report(now: datetime | None = None) -> dict:
    """Every noted source's staleness, live from Redis, for
    scripts/batch_verify.py: {"read": "ok" | "off" | "error: <type>",
    "sources": {name: staleness + last_outcome, consec_error, consec_empty,
    consec_not_ok, last_poll_at}}. Read-only (scan + hgetall). Never
    raises."""
    try:
        if not _enabled():
            return {"read": "off", "sources": {}}
        now = now or datetime.now(timezone.utc)
        cli = _redis()
        if cli is None:
            return {"read": "error: redis unavailable", "sources": {}}
        out = {}
        for name, h in sorted(_read_hashes(cli, _env()).items()):
            out[name] = {**staleness(name, h, now), "last_outcome": h.get("last_outcome"),
                         "consec_error": _int(h.get("consec_error")),
                         "consec_empty": _int(h.get("consec_empty")),
                         "consec_not_ok": _int(h.get("consec_not_ok")),
                         "last_poll_at": h.get("last_poll_at")}
        return {"read": "ok", "sources": out}
    except Exception as e:
        return {"read": f"error: {type(e).__name__}", "sources": {}}


def label(source: str, stale: dict | None) -> str:
    """The digest's name for a source: "name (stale 12.3 d)", with ">=" for
    a lower bound; the bare name when its staleness is unknown."""
    s = (stale or {}).get("stale_for_s")
    if s is None:
        return source
    amount = f"{s / 86400:.1f} d" if s >= 86400 else f"{s / 3600:.1f} h"
    return f"{source} (stale {'>=' if stale.get('stale_for_s_lower_bound') else ''}{amount})"


def _judge(book_entry: dict, h: dict, day: str) -> dict:
    """One source's entry for day: today's counts, streaks and dead_sessions
    (idempotent within a day: a rerun recomputes from the stored base)."""
    counts = {o: _int(h.get(_DAY_FIELD.format(day=day, outcome=o))) for o in OUTCOMES}
    polls = sum(counts[o] for o in _JUDGED)
    prev = book_entry or {}
    base = prev.get("dead_base", prev.get("dead_sessions", 0)) if prev.get("last_session") == day \
        else prev.get("dead_sessions", 0)
    base = _int(base)
    judged = polls > 0
    dead = judged and counts[OK] == 0
    if judged:
        dead_sessions = base + 1 if dead else 0
    else:
        dead_sessions = base
    last_ok = h.get("last_ok_at") or prev.get("last_success_at")
    days_since = None
    if last_ok:
        try:
            from datetime import date
            days_since = (date.fromisoformat(day)
                          - date.fromisoformat(_et_day(datetime.fromisoformat(last_ok)))).days
        except Exception:
            days_since = None
    blocked_only = counts[BLOCKED] > 0 and not judged
    return {"polls": polls, **counts, "judged": judged, "dead_today": dead,
            "blocked_only": blocked_only, "last_blocked_at": h.get("last_blocked_at"),
            "consec_empty": _int(h.get("consec_empty")), "consec_error": _int(h.get("consec_error")),
            "consec_not_ok": _int(h.get("consec_not_ok")),
            "last_poll_at": h.get("last_poll_at") or prev.get("last_poll_at"),
            "last_success_at": last_ok, "last_error_at": h.get("last_error_at"),
            "days_since_success": days_since, "dead_sessions": dead_sessions,
            "_book": {"last_session": day if judged else prev.get("last_session"),
                      "dead_base": base if judged else prev.get("dead_base", base),
                      "dead_sessions": dead_sessions, "last_success_at": last_ok,
                      "last_poll_at": h.get("last_poll_at") or prev.get("last_poll_at"),
                      # the counts this record saw, for the next run's late_polls
                      "counted": {"day": day, **counts}}}


def _late_polls(h: dict, prev, day: str, book_ok: bool) -> dict:
    """Record only (see the module note): {earlier day: {"final", "at_record",
    "late", "status"}} for the day fields in h older than day, which
    daily_record is about to drop. {} when there are none. Counts only;
    never raises (a surprise gives {"error": <type>})."""
    try:
        days = sorted({f.split(":")[1] for f in h
                       if f.startswith("day:") and f.count(":") == 2
                       and not f.startswith(f"day:{day}:")})
        counted = prev.get("counted") if isinstance(prev, dict) else None
        out = {}
        for d in days:
            final = {o: _int(h.get(_DAY_FIELD.format(day=d, outcome=o))) for o in OUTCOMES}
            rec = {"final": final, "at_record": None, "late": None}
            if not book_ok:
                rec["status"] = "book_unreadable"
            elif isinstance(counted, dict) and counted.get("day") == d:
                at = {o: _int(counted.get(o)) for o in OUTCOMES}
                rec.update(at_record=at, late={o: final[o] - at[o] for o in OUTCOMES},
                           status="late")
            else:
                rec["status"] = "no_snapshot"
            out[d] = rec
        return out
    except Exception as e:
        return {"error": type(e).__name__}


def daily_record(now: datetime | None = None, stale_out: dict | None = None) -> list[str]:
    """Once a day (tasks.send_daily_digest, its own try): judge each source
    for today, update the streak book, write one source_health activity row,
    and return the names dead for SOURCE_HEALTH_DEAD_SESSIONS+ sessions
    (sorted). [] when off, or when nothing is dead. A failed Redis read
    writes a row saying so, leaves the book alone, and returns []. Never
    raises. stale_out (optional dict): filled with each source's staleness
    (staleness()), for the digest line's label()."""
    try:
        if not _enabled():
            return []
        import db
        from config import SOURCE_HEALTH_DEAD_SESSIONS as threshold
        now = now or datetime.now(timezone.utc)
        env, day = _env(), _et_day(now)
        cli = _redis()
        try:
            if cli is None:
                raise RuntimeError("redis unavailable")
            hashes = _read_hashes(cli, env)
        except Exception as e:
            db.log_activity_direct(STAGE, "", f"Source health {day}: Redis read failed",
                                   "neutral", {"day": day, "env": env, "read": type(e).__name__,
                                               "sources": {}, "dead": [], "stale": []})
            return []
        book_key = f"source_health_{env}"
        try:
            book = json.loads(db.get_state_strict(book_key) or "{}")
            if not isinstance(book, dict):
                book = {}
        except Exception:
            book = None   # unreadable: judge from a blank book, don't overwrite it
        sources, new_book, late_polls = {}, dict(book or {}), {}
        for name in sorted(set(hashes) | set(book or {})):
            # before the hdel below drops them (record only)
            late = _late_polls(hashes.get(name, {}), (book or {}).get(name), day,
                               book is not None)
            if late:
                late_polls[name] = late
            entry = _judge((book or {}).get(name), hashes.get(name, {}), day)
            new_book[name] = entry.pop("_book")
            entry.update(staleness(name, hashes.get(name, {}), now, entry["last_success_at"]))
            sources[name] = entry
            if stale_out is not None:
                stale_out[name] = {k: entry[k] for k in ("stale_for_s", "stale_for_s_lower_bound",
                                                         "failing_for_s", "stale")}
            # today's day fields stay; older ones go (the hash keeps one day)
            try:
                old = [f for f in hashes.get(name, {}) if f.startswith("day:")
                       and not f.startswith(f"day:{day}:")]
                if old:
                    cli.hdel(_prefix(env) + name, *old)
            except Exception:
                pass
        dead = sorted(n for n, s in sources.items()
                      if s["dead_sessions"] >= threshold and not s["blocked_only"])
        stale = sorted(n for n, s in sources.items() if s["stale"])
        if book is not None:
            db.set_state(book_key, json.dumps(new_book, default=str))
        db.log_activity_direct(
            STAGE, "", (f"Source health {day}: {len(dead)} dead {threshold}+ sessions"
                        + (f" ({', '.join(dead)})" if dead else "")),
            "negative" if dead else "neutral",
            {"day": day, "env": env, "read": "ok" if book is not None else "book_unreadable",
             "threshold": threshold, "dead": dead, "stale": stale, "sources": sources,
             "late_polls": late_polls})
        return dead
    except Exception as e:
        log.warning(f"source health daily record failed: {type(e).__name__}: {e}")
        return []
