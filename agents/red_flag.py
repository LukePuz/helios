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
     r"|\bmiss\w*\b(?:\s+\S+){0,2}?\s+10-[QK]\b"
     # The same event without "10-Q" (audit 2026-12-07 15:23 #2): "delayed
     # SEC filing", "SEC filing delay", "quarterly earnings filing will be
     # delayed", "Missed an SEC Filing Deadline". Precision first, since a
     # match can queue a sell-capable review (reviews of d7a97e3c and
     # dc94d97c): "filing" must follow SEC / quarterly / annual / earnings,
     # so bare "delays filing", "delayed filing shows ... buy" or "missed
     # filing deadline" titles (IPO, drug, 13F, lawsuit, tax) stay out, at
     # the cost of the bare wordings of the real event.
     r"|(?<!IRS\s)\b(?:delay(?:s|ed|ing)?|postpon(?:e|es|ed|ing)|miss(?:es|ed|ing))\s+"
     r"(?:its\s+|an?\s+|the\s+)?(?:SEC|quarterly|annual|earnings)\s+filing\b"
     r"(?!\s+(?:for|of|its|an?|the|season|fee|to|with|on)\b)"
     r"|(?<!IPO\s)(?<!S-1\s)(?<!FDA\s)(?<!13F\s)(?<!merger\s)(?<!tax\s)(?<!ETF\s)(?<!court\s)"
     r"\b(?:SEC|quarterly|annual|earnings)\s+filing\s+"
     r"(?:will\s+be\s+|is\s+|was\s+|being\s+|has\s+been\s+|now\s+)?"
     r"(?:delay(?:ed)?|postponed)\b"
     # Plural, company-specific forms only (audit 2026-12-08 13:23 #1: "CEO
     # Testimony And Delayed SEC Filings Put Gove..."). A market-wide plural
     # ("Shutdown delays SEC filings", "SEC filings delayed by government
     # shutdown") stays out: "delayed" before the noun (not followed by
     # "for/of/across ..."), or "its" plus SEC / quarterly / annual / earnings
     # after the verb (review of 2b3b81db: bare "delays its reports" matched
     # jobs-report and court-filing titles).
     r"|(?<!shutdown\s)(?<!-)(?<!'s\s)(?<!s'\s)(?<!\u2019s\s)(?<!s\u2019\s)(?<!of\s)(?<!with\s)(?<!by\s)(?<!has\s)(?<!have\s)"
     r"\bdelayed\s+(?:SEC|quarterly|annual|earnings)\s+filings\b"
     r"(?!\s+(?:for|of|at|across|from|review|reviews|to|with|on|show|shows|showed|reveal|reveals|revealed|"
     r"raise|raises|raised|pile|piles|create|creates|push|pushes|include|includes|are|is)\b)"
     r"(?!\s*:)"
     r"|\b(?:delay(?:s|ed|ing)?|postpon(?:e|es|ed|ing))\s+its\s+(?:SEC|quarterly|annual|earnings)\s+filings\b"
     # Not filing on time (audit 2026-12-08 15:23 #2b): "fails to file its
     # quarterly report", "Won't File 10-Q On Time", "Late With 10-Q". The
     # object must be the periodic report (10-Q/10-K, "quarterly report";
     # bare "annual report" left out: subsidiaries' Companies House filings).
     # "will not / won't / did not file" needs an on-time qualifier
     # ("will not file 10-K after going private" stays out); no negation
     # before it ("never late with 10-K", "won't be late with", "no longer");
     # no question in the same clause (reviews of 89da28ac, 09569699).
     r"|(?<!never\s)(?<!not\s)(?<!n't\s)(?<!n\u2019t\s)(?<!no\slonger\s)"
     r"\b(?:fail(?:s|ed|ing)?\s+to|unable\s+to)\s+(?:timely\s+)?file\s+"
     r"(?:its\s+|the\s+|a\s+)?(?:10-[QK]|quarterly\s+report)\b(?![^?.:;]*\?)"
     r"|\b(?:won['\u2019]?t|will\s+not|did\s+not|didn['\u2019]?t)\s+(?:timely\s+file\s+"
     r"(?:its\s+|the\s+|a\s+)?(?:10-[QK]|quarterly\s+report)\b"
     r"|file\s+(?:its\s+|the\s+|a\s+)?(?:10-[QK]|quarterly\s+report)\s+"
     r"(?:on\s+time|by\s+(?:the\s+)?deadline|before\s+(?:the\s+)?deadline|in\s+time)\b)(?![^?.:;]*\?)"
     r"|(?<!never\s)(?<!not\s)(?<!n't\s)(?<!n\u2019t\s)(?<!no\slonger\s)(?<!rarely\s)"
     r"(?<!not\sbe\s)(?<!n't\sbe\s)(?<!n\u2019t\sbe\s)(?<!unlikely\sto\sbe\s)(?<!not\sexpected\sto\sbe\s)"
     r"\blate\s+(?:with|on|in\s+filing)\s+(?:its\s+|the\s+)?10-[QK]\b(?![^?.:;]*\?)"
     # Standard wordings of the event (audit 2026-12-08 19:23 #2b): the
     # Nasdaq notice press-release title ("Receives Nasdaq Notice Regarding
     # Late Filing of Form 10-Q"), Form 12b-25's own name ("Notification of
     # Late Filing"), "will not meet ... 10-Q deadline", an extension for the
     # report, "needs more time to file", "pushes back quarterly report",
     # "misses SEC deadline". Same negation and question guards.
     r"|(?<!after\s)(?<!following\s)(?<!for\s)(?<!penalty\s)(?<!penalties\s)(?<!after\sthe\s)(?<!after\sits\s)"
     r"(?<!following\sthe\s)(?<!following\sits\s)(?<!for\sthe\s)(?<!for\sits\s)(?<!cured\s)(?<!cures\s)(?<!resolves\s)"
     r"(?<!resolved\s)(?<!no\s)(?<!No\s)\blate\s+filing\s+of\s+(?:its\s+|the\s+)?(?:(?:annual|quarterly)\s+report\s+on\s+)?(?:Form\s+)?10-[QK]\b"
     r"(?!\s+(?:cured|resolved)\b)(?![^?.:;]*\?)"
     r"|\bnotification\s+of\s+late\s+filing\b(?![^?.:;]*\?)"
     r"|\b(?:will\s+not|won['\u2019]?t|does\s+not\s+expect\s+to|doesn['\u2019]?t\s+expect\s+to|unable\s+to)\s+meet\s+"
     r"(?:its\s+|the\s+|an?\s+)?(?:10-[QK]|quarterly\s+report|annual\s+report|SEC\s+filing|SEC)\s+(?:filing\s+)?deadline\b"
     r"(?!\s+(?:for|to|on|in)\s+(?:\S+\s+){0,3}?(?:proxy|13[FDG]|comment|letters?|rules?|ETFs?|respond|response|reply|disclos\w+|nominat\w+|polic(?:y|ies)|Wells|subpoena|settlement|Form\s+(?:[348]|S-\d|N-\w+)|XBRL|tagging|stake|clearing|T\+1)\b)(?![^?.:;]*\?)"
     r"|(?<!never\s)(?<!not\s)(?<!n't\s)(?<!n\u2019t\s)(?<!no\slonger\s)\b(?:seek(?:s|ing)?|sought|request(?:s|ed|ing)?|get(?:s|ting)?|got|granted|wins?|won)\s+(?:an?\s+|more\s+)?(?:SEC\s+|Nasdaq\s+|NYSE\s+)?"
     r"extension\s+(?:for|on|to\s+file)\s+(?:its\s+|the\s+)?(?:Form\s+)?(?:10-[QK]|quarterly\s+report|annual\s+report)\b(?![^?.:;]*\?)"
     r"|(?<!never\s)(?<!not\s)(?<!n't\s)(?<!n\u2019t\s)(?<!no\slonger\s)\bneeds?\s+more\s+time\s+to\s+file\s+(?:its\s+|the\s+)?(?:Form\s+)?(?:10-[QK]|quarterly\s+report|annual\s+report)\b(?![^?.:;]*\?)"
     r"|(?<!never\s)(?<!not\s)(?<!n't\s)(?<!n\u2019t\s)(?<!no\slonger\s)\bpush(?:es|ed|ing)?\s+back\s+(?:its\s+|the\s+)?(?:Form\s+)?(?:10-[QK]|quarterly\s+report|annual\s+report)\b(?![^?.:;]*\?)"
     r"|(?<!never\s)(?<!not\s)(?<!n't\s)(?<!n\u2019t\s)(?<!no\slonger\s)(?<!avoid\s)(?<!avoids\s)(?<!avoided\s)(?<!avoiding\s)\bmiss(?:es|ed|ing)?\s+(?:its\s+|the\s+|an?\s+)?SEC\s+(?:filing\s+|reporting\s+)?deadline\b(?!\s+(?:for|to|on|in)\s+(?:\S+\s+){0,3}?(?:proxy|13[FDG]|comment|letters?|rules?|ETFs?|respond|response|reply|disclos\w+|nominat\w+|polic(?:y|ies)|Wells|subpoena|settlement|Form\s+(?:[348]|S-\d|N-\w+)|XBRL|tagging|stake|clearing|T\+1)\b)(?![^?.:;]*\?)"),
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
# A title that says the report was filed is the event resolving, not a red
# flag ("Nvidia Files 10-Q After Delay", "finally files delayed 10-Q"): it
# removes late_filing (audit 2026-12-08 17:23 #2b), but only when the filed
# phrase opens its own clause with no negation, condition or past reference
# in front of it, is not "10-Q review/extension/notice/request" or a /A,
# and no late_filing phrase is left in the rest of the title (another
# company's filing or an older one never hides a new delay; review of
# 39142143). An NT 10-Q/10-K (the notice) is not a filed report.
LATE_FILING_RESOLVED = (
    r"\b(?:files|filed|submits|submitted)\s+(?:its\s+|the\s+)?"
    r"(?:long[-\s]?)?(?:delayed\s+|late\s+|overdue\s+|belated\s+)?"
    r"(?:10-[QK]|quarterly\s+report|annual\s+report)\b"
    r"(?!\s*/)(?!\s+(?:delay\w*|late[-\s]+filing)\b)"
    r"(?!(?!\s+(?:a\s+day\s+|days\s+|hours\s+|weeks?\s+)?(?:after|following)\b)(?:\s+\S+){0,2}?\s+(?:review|reviews|extension|notice|notification|request|form|deadline|audit)\b)"
    r"(?![^?.:;]*\?)")
_RESOLVED_PREFIX_BLOCK = (
    r"\b(?:not|never|yet|if|when|whether|unless|once|which|who|after|before|until|since|last|"
    r"unable|fails?|failed|to|will|would|could|may|might|should|can|cannot|has|have|did|is|"
    r"hasnt|havent|didnt|neither|nor|no|without|denies|denied)\b|n['\u2019]t\b")
_RESOLVED_TAIL_PATTERN = (
    r"\s+(?:(?:a|one|two|three|several)\s+(?:day|days|hours?|weeks?)\s+)?(?:after|following)\s+"
    r"(?:its\s+|the\s+|an?\s+|a\s+brief\s+)?"
    r"(?:missing|getting|seeking|winning|receiving|requesting|pushing|delaying|postponing|"
    r"NT\s+10-[QK]|notification\s+of\s+late\s+filing|nasdaq\s+notice|late[-\s]filing\s+notice|extension|delay)\b"
    r"(?:(?!\s+(?:but|and|as|while|though|yet|amid|with|now|still)\b)[^;,.:!?|\u2014\u2013])*")
CLASSES_SHA = hashlib.sha256(("\n".join("\t".join(c) for c in CLASSES)
                              + "\nresolved\t" + LATE_FILING_RESOLVED
                              + "\nresolved_prefix\t" + _RESOLVED_PREFIX_BLOCK
                              + "\nresolved_tail\t" + _RESOLVED_TAIL_PATTERN).encode()).hexdigest()[:12]
_RX = tuple((name, re.compile(rx, re.I)) for name, rx in CLASSES)
_RESOLVED_RX = re.compile(LATE_FILING_RESOLVED, re.I)
_RESOLVED_PREFIX_RX = re.compile(_RESOLVED_PREFIX_BLOCK, re.I)
# The filed phrase's own back-reference ("files 10-Q after missing SEC
# deadline", "... following Notification of Late Filing", "... after getting
# extension"): a gerund or a notice noun right after "after/following", not
# a new subject ("files 10-K after Super Micro delays 10-Q" keeps its match).
_RESOLVED_TAIL_RX = re.compile(_RESOLVED_TAIL_PATTERN, re.I)
_CLAUSE_BREAK = re.compile(r"[;,.:!?\u2014\u2013|]")


def _late_filing_resolved(t: str) -> bool:
    """True when the title's late_filing match is only the report being
    filed (LATE_FILING_RESOLVED, in a clause of its own with a plain
    subject) and no late_filing phrase is left once those spans are cut."""
    try:
        return _late_filing_resolved_inner(t)
    except Exception:
        return False      # never hide a match on an error


def _late_filing_resolved_inner(t: str) -> bool:
    spans = []
    for m in _RESOLVED_RX.finditer(t):
        starts = [x.end() for x in _CLAUSE_BREAK.finditer(t, 0, m.start())]
        prefix = t[(starts[-1] if starts else 0):m.start()]
        if _RESOLVED_PREFIX_RX.search(prefix) or len(prefix.split()) > 6:
            continue
        end = m.end()
        tail = _RESOLVED_TAIL_RX.match(t, end)
        if tail:
            end = tail.end()
        spans.append((m.start(), end))
    if not spans:
        return False
    rest, last = [], 0
    for a, b in spans:
        rest.append(t[last:a]); last = b
    rest.append(t[last:])
    late = dict(_RX)["late_filing"]
    return not late.search(" | ".join(rest))
_KEY_TTL_S = 36 * 3600    # floor; _key_ttl keeps a key through its session day


def classes(title) -> list:
    """Red-flag classes the title matches, in CLASSES order. Never raises."""
    try:
        t = str(title or "")
        found = [name for name, rx in _RX if rx.search(t)]
        if "late_filing" in found and _late_filing_resolved(t):
            found.remove("late_filing")
        return found
    except Exception:
        return []


def match_start(title) -> int | None:
    """Character offset where the earliest red-flag phrase starts in the
    title, or None (no match, or unreadable). Never raises."""
    try:
        t = str(title or "")
        starts = [m.start() for _, rx in _RX for m in [rx.search(t)] if m]
        return min(starts) if starts else None
    except Exception:
        return None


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


def _key_ttl(day: str, now=None) -> int:
    """Seconds the dedupe key for session day must live: through the end of
    that New York day plus an hour, and at least _KEY_TTL_S. An off-hours key
    set on a Saturday for Monday outlives the weekend, so a later Sunday item
    does not queue a second review (limitations audit 2026-12-05 19:23 #3).
    Falls back to _KEY_TTL_S. Never raises."""
    try:
        from datetime import date, datetime, time, timedelta, timezone
        from zoneinfo import ZoneInfo
        now = now or datetime.now(timezone.utc)
        end = datetime.combine(date.fromisoformat(day) + timedelta(days=1), time(1, 0),
                               tzinfo=ZoneInfo("America/New_York"))
        return max(_KEY_TTL_S, int((end - now).total_seconds()))
    except Exception:
        return _KEY_TTL_S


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


_BACKOFF_S = 1800


def backoff(ticker: str, cls: str, redis=None, day: str | None = None,
            seconds: int = _BACKOFF_S) -> None:
    """After a review that gave no usable verdict (72B stub, an exception):
    keep the key but shorten its life to `seconds`, so a later red-flag item
    retries after at most that long instead of at once (one review per
    (ticker, class) per window during an outage) or never (review of commit
    ea07c9e1, M1). Never raises."""
    try:
        if redis is None:
            import stop_lock
            redis = stop_lock._redis()
        redis.set(_key(ticker, cls, day or _ny_date()), "1", ex=int(seconds))
    except Exception:
        pass


def maybe_queue(ticker: str, title, held: bool, enqueue=None, redis=None,
                names_ticker=None, others_named=None, unattributed=None) -> dict | None:
    """Queue one red-flag review when a held ticker's title matches a class
    not yet reviewed today. names_ticker False (the title names another
    company, screener._title_names_ticker) records the match but queues
    nothing, and so does a non-empty others_named (other watchlist tickers
    the title names, screener._red_flag_others_named): a basket headline
    can't tell whose filing the red flag is about (limitations audit
    2026-12-05 19:23 #1). Returns a record for the screen provenance ({"classes",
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
        if others_named:
            rec["skipped"] = "multi_company_title"
            rec["others_named"] = list(others_named)[:10]
            log.info(f"[{ticker}] red flag ({', '.join(found)}) in a title that also names "
                     f"{', '.join(rec['others_named'])}; not queued")
            return rec
        if unattributed:
            # screener._red_flag_unattributed: the phrase is about another,
            # non-watchlist company (limitations audit 2026-12-05 21:23 #1).
            rec["skipped"] = "not_about_ticker"
            rec["attribution"] = str(unattributed)[:40]
            log.info(f"[{ticker}] red flag ({', '.join(found)}) not pinned on {ticker} "
                     f"({rec['attribution']}); not queued")
            return rec
        try:
            if redis is None:
                import stop_lock
                redis = stop_lock._redis()
            day = _session_day()
            cls = next((c for c in found
                        if redis.set(_key(ticker, c, day), "1", nx=True, ex=_key_ttl(day))),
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
