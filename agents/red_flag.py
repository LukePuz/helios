"""Red-flag held review (Luke via claude-jarvis@pc, bus #516, 2026-12-04).

A held name with a red-flag headline gets one dedicated position review that
asks the analyst to hold, trim or exit, instead of only the per-headline
event verdict. Built after 12-04, when held NVDA had a reported 10-Q delay
and a breakdown in "internal safeguards": 35 per-headline verdicts, all HOLD,
none of which asked whether the position should be cut.

Classes (title regexes, case-insensitive):
  late_filing        delayed or missed 10-Q/10-K, NT 10-Q/10-K, 12b-25
  internal_controls  internal controls/safeguards, material weakness
  restatement        restatement, restated results, non-reliance
  auditor_change     auditor resigns, is dismissed or replaced

One review per ticker per class per New York date (a Redis key). The review
runs on the held LLM queue (tasks.review_red_flag_hit -> crew.review_red_flag)
and routes through the normal path: a TRIM/EXIT at conviction 5+ with the
model's pass flag reaches the approval and execution path like any other
held review. RED_FLAG_REVIEW_ENABLED off: nothing is matched or queued.
"""
import hashlib
import logging
import re

log = logging.getLogger(__name__)

CLASSES = (
    ("late_filing",
     r"\b(?:NT\s+10-[QK]|12b-25)\b"
     r"|\b(?:delay\w*|postpon\w*)\b(?:\s+\S+){0,4}?\s+(?:10-[QK]|quarterly\s+(?:financial\s+)?(?:report|filing)|annual\s+report)\b"
     r"|\b10-[QK]\b(?:\s+\S+){0,2}?\s+(?:delay(?:ed|s)?|late)\b"
     r"|\bmiss\w*\b(?:\s+\S+){0,2}?\s+10-[QK]\b"),
    ("internal_controls",
     r"\binternal\s+(?:accounting\s+)?(?:controls?|safeguards?)\b|\bmaterial\s+weakness(?:es)?\b"),
    ("restatement",
     r"\brestatements?\b"
     r"|\brestat(?:e|es|ed|ing)\b(?:\s+\S+){0,3}?\s+(?:financials?|results|earnings|statements|revenue|filings?)\b"
     r"|\bnon-?reliance\b"),
    ("auditor_change",
     r"\bauditors?\s+(?:has\s+|have\s+)?(?:resign\w*|quit\w*|dismiss\w*|fired|replaced|withdr\w*)\b"
     r"|\b(?:dismiss\w*|fire[sd]|replac\w*|drop\w*)\s+(?:its\s+|the\s+)?(?:independent\s+)?auditors?\b"
     r"|\bresign\w*\s+as\s+(?:\S+\s+){0,3}?auditors?\b"),
)
LABELS = {
    "late_filing": "a late or delayed 10-Q/10-K filing",
    "internal_controls": "an internal-controls problem",
    "restatement": "a restatement of reported results",
    "auditor_change": "an auditor change",
}
CLASSES_SHA = hashlib.sha256("\n".join("\t".join(c) for c in CLASSES).encode()).hexdigest()[:12]
_RX = tuple((name, re.compile(rx, re.I)) for name, rx in CLASSES)
_KEY_TTL_S = 36 * 3600


def classes(title) -> list:
    """Red-flag classes the title matches, in CLASSES order. Never raises."""
    try:
        t = str(title or "")
        return [name for name, rx in _RX if rx.search(t)]
    except Exception:
        return []


def _ny_date() -> str:
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/New_York")).date().isoformat()


def _session_day(now=None) -> str:
    """The session a review will run in: today's New York date in market
    hours, else the date of the next open, so off-hours items (an evening,
    a weekend) share one key and one review at the open."""
    from datetime import datetime, timezone
    from zoneinfo import ZoneInfo
    from market_data import is_market_hours, next_market_open
    now = now or datetime.now(timezone.utc)
    at = now if is_market_hours(now) else next_market_open(now)
    return at.astimezone(ZoneInfo("America/New_York")).date().isoformat()


def _key(ticker: str, cls: str, day: str) -> str:
    return f"helios:red_flag:{ticker}:{cls}:{day}"


def _enqueue(ticker: str, cls: str, title: str, day: str | None = None) -> None:
    """On the held LLM queue: now in market hours, else about five minutes
    after the next open, so a sale it routes can execute (outside market
    hours execution skips a sale instead of deferring it)."""
    from datetime import datetime, timedelta, timezone
    import tasks
    from market_data import is_market_hours, next_market_open
    now = datetime.now(timezone.utc)
    kw = {"queue": tasks.LLM_QUEUE_HELD}
    if is_market_hours(now):
        kw["expires"] = 6 * 3600
    else:
        eta = next_market_open(now) + timedelta(minutes=5)
        kw.update(eta=eta, expires=eta + timedelta(hours=6))
    tasks.review_red_flag_hit.apply_async(args=[ticker, cls, str(title or "")[:300], day], **kw)


def release(ticker: str, cls: str, redis=None, day: str | None = None) -> None:
    """Free the key for (ticker, class, session day) after a review that
    could not run, so the next red-flag item retries. day defaults to
    today's New York date. Never raises."""
    try:
        if redis is None:
            import stop_lock
            redis = stop_lock._redis()
        redis.delete(_key(ticker, cls, day or _ny_date()))
    except Exception:
        pass


def maybe_queue(ticker: str, title, held: bool, enqueue=None, redis=None,
                names_ticker=None) -> dict | None:
    """Queue one red-flag review when a held ticker's title matches a class
    not yet reviewed today. names_ticker False (the title names another
    company, screener._title_names_ticker) records the match but queues
    nothing. Returns a record for the screen provenance ({"classes",
    "queued", "classes_sha", "skipped"?}), or None when the switch is off,
    nothing is held or nothing matched. Never raises."""
    try:
        import config
        if not getattr(config, "RED_FLAG_REVIEW_ENABLED", False) or not held:
            return None
        found = classes(title)
        if not found:
            return None
        rec = {"classes": found, "queued": None, "classes_sha": CLASSES_SHA}
        if names_ticker is False:
            rec["skipped"] = "title_names_another_company"
            return rec
        try:
            if redis is None:
                import stop_lock
                redis = stop_lock._redis()
            day = _session_day()
            cls = next((c for c in found
                        if redis.set(_key(ticker, c, day), "1", nx=True, ex=_KEY_TTL_S)),
                       None)
        except Exception as e:
            log.warning(f"[{ticker}] red-flag review not queued: dedupe key unavailable: {type(e).__name__}")
            rec["skipped"] = "redis_unavailable"
            return rec
        if cls is None:
            rec["skipped"] = "already_reviewed_today"
            log.info(f"[{ticker}] red flag ({', '.join(found)}) already reviewed today; not queued")
            return rec
        try:
            (enqueue or _enqueue)(ticker, cls, title, day)
        except Exception as e:
            log.warning(f"[{ticker}] red-flag review not queued: {type(e).__name__}: {e}")
            rec["skipped"] = "enqueue_failed"
            release(ticker, cls, redis, day=day)
            return rec
        rec["queued"] = cls
        log.warning(f"[{ticker}] red flag on a held position ({LABELS.get(cls, cls)}): "
                    f"position review queued")
        return rec
    except Exception as e:
        log.warning(f"[{ticker}] red-flag check failed: {type(e).__name__}")
        return None


def review_event(ticker: str, cls: str, title: str) -> dict:
    """The review event the analyst sees (title and text reach the brief)."""
    label = LABELS.get(cls, cls)
    return {
        "ticker": ticker, "source": "red_flag", "type": "red flag review",
        "title": f"Red flag on a held position — {ticker}: {label}",
        "text": (f"{ticker} is held. A report points to {label}: \"{str(title or '')[:300]}\". "
                 f"Judge whether this breaks or impairs the thesis, or adds risk the position should "
                 f"not carry (into the next session, a weekend or the next filing), and decide "
                 f"whether to hold, trim or exit. If you decide to trim or exit now, set "
                 f"pass_to_risk to true."),
        "red_flag_class": cls,
    }
