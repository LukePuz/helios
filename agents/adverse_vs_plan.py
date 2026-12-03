"""adverse_vs_plan: a held event verdict beside the plan it was judged against
(audit 2026-11-26 16:53 #1). Record only.

plans.plan_says reads price and date only, so a held HOLD is FOLLOW "within
plan" whatever the news, and the plan's stored primary_risk is never compared
with an event. This record stores, on each held event verdict, the raw fields
needed to make that comparison later:

  title_tone, new_fact     the trigger's screener tone tag and new-fact read
  primary_risk             the judged plan's own risk sentence (None when no
                           plan was judged: SEEDED, NEW_PLAN, NO_PLAN)
  catalyst_event / _date   the verdict's catalyst as the model wrote it
  catalyst_kind            catalyst_check's kind (earnings_claim.catalyst_kind_of)
  plan_says / plan_why     what the plan called for, and why
  relation                 the plan relation (FOLLOW, DIVERGE, REVISE, ...)

catalyst_is_resolution is an engineering flag, not a study measure: whether
catalyst.event matches one of RESOLUTION_PATTERNS (the verdict names the end
of something as its catalyst: an outage resolved, a probe concluded, export
curbs eased). The patterns are a labelling choice; they carry a version and
a sha, and the raw text is stored beside the flag so any other rule can be
applied to the same rows. Nothing reads the record back: not the prompt, the
gates, the plan or an order.
"""
import hashlib
import json
import re

VERSION = 1
RESOLUTION_REGEX_VERSION = 1

# (name, pattern), matched case-insensitively on catalyst.event.
RESOLUTION_PATTERNS = (
    ("resolution", r"\bresol(?:ution|ve|ves|ved|ving)\b"),
    ("resumption", r"\bresum(?:e|es|ed|ing|ption)\b"),
    ("easing", r"\beas(?:e|es|ed|ing)\b(?!\s+of\s+use)"),
    ("lifting", r"\blift(?:ed|ing)\b"),
    ("clearance", r"\bclear(?:ance|ed|ing)\b"),
    ("settlement", r"\bsettle(?:s|d|ment)?\b"),
    ("restoration", r"\brestor(?:e|es|ed|ing|ation)\b"),
    ("dismissal", r"\bdismiss(?:al|ed)\b"),
    ("conclusion", r"\bconclu(?:de|des|ded|sion)\b"),
)
_COMPILED = tuple((n, re.compile(p, re.I)) for n, p in RESOLUTION_PATTERNS)
_TEXT_MAX = 300


def regex_sha() -> str:
    """sha256 over the pattern list (names and patterns, in order), first 12."""
    body = json.dumps([list(p) for p in RESOLUTION_PATTERNS], separators=(",", ":"))
    return hashlib.sha256(body.encode()).hexdigest()[:12]


def resolution_matches(event_text) -> list[str] | None:
    """The names of the patterns catalyst.event matches, in pattern order;
    None when there is no event text."""
    if not isinstance(event_text, str) or not event_text.strip():
        return None
    return [n for n, rx in _COMPILED if rx.search(event_text)]


def _text(v, n: int = _TEXT_MAX):
    return v[:n] if isinstance(v, str) and v else None


def adverse_vs_plan_record(trigger: dict | None, parsed: dict | None, plan_rec: dict | None,
                           judged_plan: dict | None, catalyst_kind) -> dict | None:
    """The record for one verdict, or None when it is not a held event
    verdict (trigger.path "event" and the plan observation's held True).
    judged_plan is the active plan the verdict was classified against
    (plans.observe's seen["plan"]); None when none was. Pure; never raises
    on malformed fields (a non-dict reads as empty)."""
    trig = trigger if isinstance(trigger, dict) else {}
    rec = plan_rec if isinstance(plan_rec, dict) else {}
    if trig.get("path") != "event" or rec.get("held") is not True:
        return None
    plan = judged_plan if isinstance(judged_plan, dict) else {}
    p = parsed if isinstance(parsed, dict) else {}
    cat = p.get("catalyst") if isinstance(p.get("catalyst"), dict) else {}
    event = cat.get("event")
    matches = resolution_matches(event)
    nf = trig.get("new_fact")
    raw_date = cat.get("date")
    return {
        "version": VERSION,
        "flag_kind": "engineering_flag",
        "plan_id": plan.get("id"),
        "relation": rec.get("relation"),
        "plan_says": rec.get("plan_says"),
        "plan_why": rec.get("plan_why"),
        "title_tone": trig.get("title_tone"),
        "new_fact": nf if isinstance(nf, bool) else None,
        "primary_risk": _text(plan.get("primary_risk")),
        "catalyst_event": _text(event),
        "catalyst_date": _text(raw_date if isinstance(raw_date, str) else
                               (str(raw_date) if raw_date is not None else None), 40),
        "catalyst_kind": catalyst_kind if isinstance(catalyst_kind, str) else None,
        "catalyst_is_resolution": bool(matches) if matches is not None else None,
        "resolution_matches": matches,
        "resolution_regex_version": RESOLUTION_REGEX_VERSION,
        "resolution_regex_sha": regex_sha(),
    }
