"""Record-only dated-event key for screener items (option W1 + source S1 in
"08 Helios Engineering/held-dated-events-design.md"; audits 2026-12-03 09:23
#2 and 2026-12-07 07:23 #2).

A title that names a calendar date or weekday may announce an event ahead
("Nvidia Is Expected to Miss Its 10-Q Deadline", "...Nvidia 10-Q All on
Wednesday", "Prediction: Dec. 17 Will Be a Crucial Moment for Nvidia
Stock"). The screener judges such items as "no new fact" and nothing keeps
the date. This key keeps it on the screen row's provenance: each date
mention resolved against the screen time, its precision, whether it lies
ahead, and the event words in the title. Computed from the title alone (no
I/O). Nothing reads it: the screen, the prompt (and its sha), the brief,
the gate and routing are unchanged. What counts as a dated event, and any
use of these records, is Luke's (design note, "What stays Luke's"); the
matched terms are stored so any definition can be applied later.

Only the matched date text and event words are kept, never the title.
Limits: a date in a title is often a past date ("shares fell Nov. 25"),
hence is_future (after the screen date) and is_today; a weekday is read as
the nearest such day within 3 days either side of the screen date (a
"Thursday" named on a Monday reads as ahead, whether it is or not); an n/n
date is read as month/day; years in titles are ignored.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta

DATED_EVENT_VERSION = 2
MAX_DATES = 3

_MONTHS = {"jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6, "jul": 7, "aug": 8,
           "sep": 9, "oct": 10, "nov": 11, "dec": 12}
_MONTH_RE = (r"(?P<mon>jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|june?|july?|"
             r"aug(?:ust)?|sept?(?:ember)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?)")
_MONTH_DAY = re.compile(_MONTH_RE + r"\.?\s+(?P<day>\d{1,2})(?:st|nd|rd|th)?\b", re.I)
_NUMERIC = re.compile(r"(?<![\d/$.])(?P<m>1[0-2]|0?[1-9])/(?P<d>3[01]|[12]\d|0?[1-9])(?![\d/%])")
_WEEKDAYS = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
_WEEKDAY = re.compile(r"\b(?P<wd>" + "|".join(_WEEKDAYS) + r")\b", re.I)
_RELATIVE = re.compile(r"\b(?P<rel>tomorrow|next week)\b", re.I)

# Event words, recorded beside the dates (not a filter).
EVENT_TERMS = (
    "deadline", "hearing", "testimony", "testify", "earnings", "results", "report", "reports",
    "10-q", "10-k", "filing", "vote", "meeting", "investor day", "analyst day", "conference",
    "keynote", "launch", "event", "fomc", "fed", "cpi", "jobs report", "payrolls", "ruling",
    "trial", "verdict", "decision", "guidance", "expiry", "expiration", "split", "dividend",
    "lock-up", "lockup", "ipo", "delisting", "investigation", "probe", "court",
)
_TERM_RE = re.compile(r"(?<![\w-])(" + "|".join(re.escape(t) for t in sorted(set(EVENT_TERMS),
                                                                         key=len, reverse=True))
                      + r")(?![\w-])", re.I)


def _resolve_month_day(month: int, day: int, today: date) -> date | None:
    """The year that puts the date nearest the screen date: this year, or
    next year when this year's date is more than 183 days past."""
    try:
        d = date(today.year, month, day)
    except ValueError:
        return None
    if (today - d).days > 183:
        try:
            d = date(today.year + 1, month, day)
        except ValueError:
            return None
    return d


def _mentions(title: str, today: date) -> list[dict]:
    out = []
    for m in _MONTH_DAY.finditer(title):
        d = _resolve_month_day(_MONTHS[m.group("mon").lower()[:3]], int(m.group("day")), today)
        if d:
            out.append((m.start(), {"text": m.group(0), "date": d, "precision": "day"}))
    for m in _NUMERIC.finditer(title):
        d = _resolve_month_day(int(m.group("m")), int(m.group("d")), today)
        if d:
            out.append((m.start(), {"text": m.group(0), "date": d, "precision": "day"}))
    for m in _WEEKDAY.finditer(title):
        # The nearest such day, -3..+3 days from the screen date: on a
        # Monday "on Friday" is the past Friday, "Wednesday" the coming one
        # (audit 2026-12-07 09:23 #2).
        ahead = (_WEEKDAYS.index(m.group("wd").lower()) - today.weekday()) % 7
        if ahead > 3:
            ahead -= 7
        out.append((m.start(), {"text": m.group(0), "date": today + timedelta(days=ahead),
                                "precision": "weekday"}))
    for m in _RELATIVE.finditer(title):
        rel = m.group("rel").lower()
        d = today + timedelta(days=1) if rel == "tomorrow" else \
            today + timedelta(days=7 - today.weekday())
        out.append((m.start(), {"text": m.group(0), "date": d,
                                "precision": "day" if rel == "tomorrow" else "week"}))
    return [x for _, x in sorted(out, key=lambda t: t[0])]


def dated_event_record(title, now=None) -> dict | None:
    """{"dates": [{"text", "date", "precision", "days_ahead", "is_future",
    "is_today"}]
    (at most MAX_DATES, in title order), "any_future", "event_terms",
    "version"} for a title naming a date, weekday, "tomorrow" or "next
    week"; None for every other title. now: the screen time (a datetime
    in ET or naive ET, or a date; default today). Never raises: {"error"}
    on a failure."""
    try:
        if not title or not isinstance(title, str):
            return None
        if now is None:
            from zoneinfo import ZoneInfo
            now = datetime.now(ZoneInfo("America/New_York"))
        today = now.date() if isinstance(now, datetime) else now
        found = _mentions(title, today)
        if not found:
            return None
        dates = []
        for f in found[:MAX_DATES]:
            ahead = (f["date"] - today).days
            dates.append({"text": f["text"][:20], "date": f["date"].isoformat(),
                          "precision": f["precision"], "days_ahead": ahead,
                          "is_future": ahead > 0, "is_today": ahead == 0})
        terms = sorted({t.lower() for t in _TERM_RE.findall(title)})
        return {"dates": dates, "any_future": any(d["is_future"] for d in dates),
                "event_terms": terms, "version": DATED_EVENT_VERSION}
    except Exception as e:
        return {"error": type(e).__name__}
