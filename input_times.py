"""Was everything the analyst read dated before its decision?

check_prompt(prompt, decided_at) reads the date stamps a stored prompt prints
beside its inputs and compares each with the time the brief was built (its
"Generated:" line), or with the decision time when that line is missing.

Stamps read, inside the situation brief only:
  (published ...)            news and event items
  [NEWS | score=.. | DATE]   items recalled from memory, filings included
  (as of DATE)               macro series and similar
  (levels computed ...)      the price-structure block
  Latest thesis (DATE), Recent verdicts: DATE ...

A stamp with a time is late when it is after the brief's minute. A stamp with
only a date is late when the date is after the brief's day (the later of the
New York and UTC day): the same day can't be judged. The catalyst calendar
lists future events on purpose and is skipped. Macro "as of" dates are the
period a number describes, not its release time, so they can only show an
impossible date. Sections that print no stamp are named, not judged. Dates
inside a document's own text are not read. Pure functions; no I/O.
"""
from __future__ import annotations

import re
from datetime import date, datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")
VERSION = 1
_SECTION = re.compile(r"^=== (.+?) ===\s*$")
_GENERATED = re.compile(r"^Generated: \w+ (\w+ \d{1,2}, \d{4} \d{1,2}:\d{2} [AP]M) ET", re.M)
_D = r"(\d{4}-\d{2}-\d{2})"
_PUBLISHED = re.compile(r"\(published ([^()]{8,40})\)")
_MEMORY = re.compile(r"^\[[A-Z_ ]+ \| score=[^|]*\| ([^\]|]{8,40})\]")
_DATED = (("as_of", re.compile(r"\(as of " + _D + r"\)")),
          ("levels", re.compile(r"\(levels computed " + _D)),
          ("thesis", re.compile(r"^Latest thesis \(" + _D + r"\)")))
_VERDICTS = re.compile(r"^Recent verdicts: (.*)")
_SKIP = ("UPCOMING CATALYST CALENDAR",)
# A recalled document can contain "=== ... ===" lines of its own, so the
# memory block ends only at one of these.
_MEMORY_BLOCK, _AFTER_MEMORY = "RELEVANT HISTORICAL CONTEXT", ("RELATED SYMBOLS", "YOUR TASK")


def generated_at(prompt: str) -> datetime | None:
    m = _GENERATED.search(prompt)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%B %d, %Y %I:%M %p").replace(tzinfo=NY)
    except ValueError:
        return None


def parse_stamp(text: str) -> datetime | date | None:
    """An aware datetime, a date when the stamp has no time or no zone, or
    None when it can't be read."""
    t = text.strip()
    if re.fullmatch(_D, t):
        try:
            return date.fromisoformat(t)
        except ValueError:
            return None
    m = re.fullmatch(_D + r"[ T](\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?) ?(UTC|GMT|Z|[+-]\d{2}:?\d{2})?", t)
    try:
        if m:
            zone = m.group(3)
            if not zone:
                return date.fromisoformat(m.group(1))
            return datetime.fromisoformat(
                f"{m.group(1)}T{m.group(2)}{'+00:00' if zone in ('UTC', 'GMT', 'Z') else zone}")
        d = parsedate_to_datetime(t)
        return d if d.tzinfo else d.date()
    except (TypeError, ValueError, IndexError):
        return None


def stamps(prompt: str) -> tuple[list[tuple[str, str, str]], list[str]]:
    """([(section, kind, stamp text)], sections without any stamp)."""
    out, section, seen, dated = [], None, [], set()
    for line in prompt.splitlines():
        m = _SECTION.match(line)
        if m:
            name = m.group(1)
            if section and section.startswith(_MEMORY_BLOCK) and not name.startswith(_AFTER_MEMORY):
                continue
            if name.startswith("YOUR TASK"):
                break
            if section is None and name != "SITUATION BRIEF":
                continue                      # the fixed text before the brief
            section = name
            seen.append(name)
            continue
        if section is None or section.startswith(_SKIP):
            continue
        found = [("published", x) for x in _PUBLISHED.findall(line)]
        found += [("memory", x) for x in _MEMORY.findall(line)]
        for kind, rx in _DATED:
            found += [(kind, x) for x in rx.findall(line)]
        v = _VERDICTS.match(line)
        if v:
            found += [("verdict", x) for x in re.findall(_D, v.group(1))]
        if found:
            dated.add(section)
            out += [(section, kind, x) for kind, x in found]
    return out, [s for s in dict.fromkeys(seen) if s not in dated and not s.startswith(_SKIP)]


def summarize(rows) -> dict:
    """One record for [(signal id, decision time, prompt)]: totals, every late
    or unreadable input with its signal id, how often each section printed no
    stamp, and per signal [stamps, latest input, brief time, late]."""
    out = {"version": VERSION, "n": 0, "n_late": 0, "n_no_brief_time": 0, "n_unparsed": 0,
           "late": [], "undated_sections": {}, "signals": {}}
    for sid, decided_at, prompt in rows:
        r = check_prompt(prompt, decided_at)
        out["n"] += 1
        out["n_late"] += bool(r["late"])
        out["n_no_brief_time"] += r["basis"] != "brief"
        out["n_unparsed"] += r["unparsed"]
        out["late"] += [[sid, *x] for x in r["late"]]
        for s in r["undated_sections"]:
            s = s.split(" — ")[0]
            s = "TECHNICALS" if s.endswith(" TECHNICALS") else s
            out["undated_sections"][s] = out["undated_sections"].get(s, 0) + 1
        out["signals"][str(sid)] = [r["n"], r["latest"], r["at"], len(r["late"])]
    out["late"] = out["late"][:100]
    return out


def check_prompt(prompt: str, decided_at: datetime) -> dict:
    """{"at", "basis", "n", "latest", "late", "unparsed", "undated_sections"}.
    late: [section, kind, stamp] for each input dated after the brief."""
    built = generated_at(prompt)
    at = built or decided_at
    limit = at + timedelta(minutes=1) if built else at      # the line prints whole minutes
    last_day = max(at.astimezone(NY).date(), at.astimezone(timezone.utc).date())
    found, undated = stamps(prompt)
    late, unparsed, latest = [], 0, None
    for section, kind, text in found:
        t = parse_stamp(text)
        if t is None:
            unparsed += 1
        elif isinstance(t, datetime):
            latest = t if latest is None or t > latest else latest
            if t >= limit:
                late.append([section, kind, text])
        elif t > last_day:
            late.append([section, kind, text])
    return {"at": at.astimezone(timezone.utc).isoformat(timespec="minutes"),
            "basis": "brief" if built else "verdict_row", "n": len(found),
            "latest": latest.astimezone(timezone.utc).isoformat(timespec="minutes") if latest else None,
            "late": late, "unparsed": unparsed, "undated_sections": undated}
