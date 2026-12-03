"""Record only (roadmap 04el, audit 2026-11-24-1656 #3): cross-ticker title
consistency of the screener.

One headline reaches the screener once per ticker it is tagged to, and the
7B judges each copy on its own: "Microsoft (MSFT) Is One of the Safest Ways
to Own AI" was screened out under GOOG at 16:25:55 ("Opinion piece") and
passed under MSFT at 16:27:48 as immediate with new_fact true.

title_xticker_record runs in screener.screen after the 7B reply (nothing is
read before the call) and is stored as provenance.title_xticker on the
screener row. Its source is Redis, not the database: each screen appends a
compact entry (ticker, time, relevant, new_fact, urgency, title_names_ticker)
to helios:title_xticker:<env>:<sha of the normalised title>, keeps the last
KEEP entries and lets the key expire after TITLE_XTICKER_WINDOW_MIN minutes;
in the same MULTI/EXEC round trip it reads the entries already there, so it
sees the screens of the same title that came before it (on any worker) and
not its own. Titles are matched on agents.story_dedup.normalise_title (the
publisher suffix removed on news.google.com links) of the first 200
characters, as the screener row stores the title. For each earlier screen of
another ticker within the window it records the ticker, when, its outcome
and whether the title names that ticker, and whether the outcomes disagree
with this one. The entry carries no signal_id: the row is written after the
screen returns. The Redis client has its own short socket timeout
(TITLE_XTICKER_REDIS_TIMEOUT_MS); a failure gives read "error: <class>".

scripts/screen_new_fact_readout.py derives the same matches from the
screener rows in the database, for any day (match_earlier, compare).

Nothing reads it: routing, the prompt and the screener's decision are
unchanged; whether relevance should require new_fact, or a title be judged
once across tickers, is Luke's. Never raises.
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta, timezone

log = logging.getLogger(__name__)

VERSION = 2
KEEP = 10                 # entries kept per title key
MAX_EARLIER = 5
_TITLE_CAP = 200          # crew.event_item_fields stores this much of the title


def _bool(v):
    """'true' / 'false' (a jsonb ->> read) or a bool, else None."""
    if isinstance(v, bool):
        return v
    if v in ("true", "false"):
        return v == "true"
    return None


def norm_title(title, url) -> str | None:
    """The match key: story_dedup.normalise_title of the stored title."""
    from agents.story_dedup import is_google_news, normalise_title
    t = str(title or "")[:_TITLE_CAP]
    return normalise_title(t, strip_publisher=is_google_news(url)) if t else None


def match_earlier(key: str | None, ticker: str, rows: list[dict], now: datetime,
                  window_min: float) -> list[dict]:
    """Earlier screener rows of other tickers with the same match key within
    window_min before now, newest first, at most MAX_EARLIER. rows: {id,
    ticker, ts, signal, title, url, new_fact, urgency, names_ticker}. Pure."""
    if not key:
        return []
    lo = now - timedelta(minutes=window_min)
    out = []
    for r in sorted(rows, key=lambda r: r["ts"], reverse=True):
        if r["ticker"] == ticker or not (lo <= r["ts"] <= now):
            continue
        if norm_title(r.get("title"), r.get("url")) != key:
            continue
        out.append({"ticker": r["ticker"], "signal_id": r.get("id"),
                    "at": r["ts"].isoformat(),
                    "seconds_before": round((now - r["ts"]).total_seconds()),
                    "relevant": r.get("signal") == "SCREENED_IN",
                    "new_fact": _bool(r.get("new_fact")), "urgency": r.get("urgency"),
                    "title_names_ticker": _bool(r.get("names_ticker"))})
        if len(out) >= MAX_EARLIER:
            break
    return out


def compare(relevant, new_fact, earlier: list[dict]) -> dict:
    """Whether this screen's outcome disagrees with any earlier match: on
    relevant, and on new_fact where both sides have one. Pure."""
    rel = bool(relevant)
    d_rel = any(e["relevant"] != rel for e in earlier)
    nf = _bool(new_fact)
    d_nf = nf is not None and any(e["new_fact"] is not None and e["new_fact"] != nf
                                  for e in earlier)
    return {"disagree_relevant": d_rel, "disagree_new_fact": d_nf, "disagree": d_rel or d_nf}


_CLIENT: dict = {}


def _redis(timeout_s: float):
    """A Redis client of this module's own, with a short socket timeout (the
    shared stop_lock client waits up to 5 s), cached per timeout."""
    if timeout_s not in _CLIENT:
        import os
        import redis
        _CLIENT[timeout_s] = redis.Redis.from_url(
            os.getenv("REDIS_URL", "redis://localhost:6379/0"),
            socket_timeout=timeout_s, socket_connect_timeout=timeout_s)
    return _CLIENT[timeout_s]


def redis_key(key: str, env: str) -> str:
    import hashlib
    return f"helios:title_xticker:{env}:{hashlib.sha256(key.encode()).hexdigest()[:16]}"


def entry(ticker: str, now: datetime, relevant, new_fact, urgency, names_ticker) -> str:
    """The compact JSON entry one screen appends."""
    import json
    return json.dumps({"t": ticker, "sid": None, "at": now.isoformat(), "rel": bool(relevant),
                       "nf": _bool(new_fact), "urg": urgency, "nt": _bool(names_ticker)},
                      separators=(",", ":"))


def from_entries(raw: list, ticker: str, now: datetime, window_min: float) -> tuple[list, int]:
    """(earlier matches newest first, at most MAX_EARLIER; entries that
    didn't parse) from the list's entries, in match_earlier's shape. Pure."""
    import json
    rows, bad = [], 0
    for r in raw or []:
        try:
            e = json.loads(r.decode() if isinstance(r, bytes) else r)
            rows.append({"id": e.get("sid"), "ticker": e["t"], "ts": datetime.fromisoformat(e["at"]),
                         "signal": "SCREENED_IN" if e.get("rel") else "SCREENED_OUT",
                         "new_fact": e.get("nf"), "urgency": e.get("urg"), "names_ticker": e.get("nt")})
        except Exception:
            bad += 1
    lo = now - timedelta(minutes=window_min)
    out = []
    for r in sorted(rows, key=lambda r: r["ts"], reverse=True):
        if r["ticker"] == ticker or not (lo <= r["ts"] <= now):
            continue
        out.append({"ticker": r["ticker"], "signal_id": r["id"], "at": r["ts"].isoformat(),
                    "seconds_before": round((now - r["ts"]).total_seconds()),
                    "relevant": r["signal"] == "SCREENED_IN", "new_fact": _bool(r["new_fact"]),
                    "urgency": r["urgency"], "title_names_ticker": _bool(r["names_ticker"])})
        if len(out) >= MAX_EARLIER:
            break
    return out, bad


def title_xticker_record(ticker: str, title, url, relevant, new_fact, urgency,
                         names_ticker, now: datetime | None = None) -> dict | None:
    """provenance.title_xticker for one screen (see the module note). None
    when the switch is off or the item has no title. A Redis failure gives
    read "error: <class>" and no match. Never raises."""
    try:
        import config
        if not getattr(config, "TITLE_XTICKER_SHADOW_ENABLED", False):
            return None
        key = norm_title(title, url)
        if not key:
            return None
        now = now or datetime.now(timezone.utc)
        window = float(getattr(config, "TITLE_XTICKER_WINDOW_MIN", 30))
        timeout_ms = int(getattr(config, "TITLE_XTICKER_REDIS_TIMEOUT_MS", 500))
        rec = {"version": VERSION, "source": "redis", "window_min": window,
               "timeout_ms": timeout_ms, "relevant": bool(relevant), "new_fact": _bool(new_fact),
               "urgency": urgency, "title_names_ticker": _bool(names_ticker)}
        t0 = time.monotonic()
        try:
            env = getattr(config, "TRADING_ENV", None) or "unknown"
            rk = redis_key(key, env)
            pipe = _redis(timeout_ms / 1000.0).pipeline(transaction=True)
            pipe.lrange(rk, 0, -1)
            pipe.rpush(rk, entry(ticker, now, relevant, new_fact, urgency, names_ticker))
            pipe.ltrim(rk, -KEEP, -1)
            pipe.expire(rk, int(window * 60))
            raw = pipe.execute()[0]
        except Exception as e:
            log.warning(f"[{ticker}] title cross-ticker Redis call failed (record only): {e}")
            rec.update(read=f"error: {type(e).__name__}", matched=None, earlier=None,
                       elapsed_ms=round((time.monotonic() - t0) * 1000))
            return rec
        earlier, bad = from_entries(raw, ticker, now, window)
        rec.update(read="ok", entries_read=len(raw or []), entries_bad=bad, matched=len(earlier),
                   earlier=earlier, **compare(relevant, new_fact, earlier),
                   elapsed_ms=round((time.monotonic() - t0) * 1000))
        return rec
    except Exception as e:
        log.debug(f"[{ticker}] title cross-ticker record failed: {e}")
        return {"version": VERSION, "error": type(e).__name__}
