"""Plan breach follow-up readout: for each analyst plan whose
invalidation_price was crossed while the plan was in force, the next
analyst verdicts on that ticker after the crossing, and what they did.

Engineering diagnostic (pilot phase), not a study result. It asks whether
plans get loosened after a breach without a new fact; it applies no rule
and no threshold, and what any of it means for the plan logic is Luke's.
Percent, counts, ids, hours and labels only: no price, dollar figure or
share count is printed.

    env -C ~/Desktop/trading_bot SUPABASE_PORT=6543 venv/bin/python \
        scripts/plan_breach_followup_readout.py [--since 2026-10-28] \
        [--until 2026-12-06] [--env live] [--anchor close|open] [--out FILE] [--json FILE]

Definitions:
  - Plans: trade_plans rows created in [--since, --until) (New York dates;
    default since 2026-10-28, until tomorrow) in --env or with a NULL env,
    any source (analyst, held_seed).
  - Crossing (plan_forward_readout's window, in-force and intraday hit
    rule, imported from it): the cached daily bars (price_history) of the
    full sessions from the first 09:30 ET open at or after created_at
    through horizon_end (horizon_sessions); a session counts as in force
    when its date is on or before closed_at's New York date (any session
    while the plan is still open). The crossing is the first such session
    whose low is at or below invalidation_price. A plan whose invalidation
    is at or above its entry_price at creation is "level past entry at
    creation"; one with no invalidation or entry is "level missing"; a NaN
    or infinite level, or a NaN or infinite low at or before the crossing
    (any session when none crossed), is "non-finite". None of these is
    scored, each is counted.
  - Crossing time (--anchor): daily bars carry no time of day, so the
    crossing is placed at the crossing session's 16:00 ET close (default,
    "close": the first time the bar is known to have crossed) or its
    09:30 ET open ("open": may include verdicts made before the low
    printed). Under "close", the verdicts inside the crossing session
    (09:30 to 16:00 ET) are counted per plan as "in-session, unordered"
    and are not follow-ups.
  - Analyst verdicts: signals rows on the plan's ticker that are not one
    of db._NON_ANALYST_SIGNALS, in --env, or with a NULL env and no
    db.DEGRADED_SIGNAL_PREFIX reasoning (db.get_same_day_verdicts' filter).
    Follow-ups: the first FOLLOWUP_N (3) of them at or after the crossing
    time, by timestamp then id, with no upper time bound (they may fall
    after --until). Fewer than 3 is reported as such.
  - Action label: decision.final_action, else decision.model_action, else
    signals.signal (the label's source is counted).
  - REVISE: provenance.plan.relation == "REVISE".
  - New plan: the plan a verdict wrote: provenance.plan.new_plan_id on a
    REVISE, provenance.plan.plan_id on a NEW_PLAN or SEEDED. Its
    invalidation as % from the price at the time = (new plan's
    invalidation_price / provenance.plan.price - 1) x 100, where
    provenance.plan.price is the verdict's brief price that plans.observe
    built the plan at; when that is missing, the new plan's entry_price is
    used and the row is marked "entry". A held_seed (SEEDED) plan's
    invalidation is the position's recorded stop.
  - Story key: provenance.trigger.story_dedup.story_key (one per verdict;
    set on event analyses only). The plan's creator is the verdict whose
    new plan (above) is the breached plan, earliest first. Per follow-up:
    "new key" (it has a key and it differs from the creator's, including
    a creator with no key), "same key", "no key" (the follow-up has none),
    "creator not found" (no creating verdict read).
  - Summary bucket per follow-up: REVISE when the relation is REVISE,
    else HOLD, EXIT or TRIM by the action label, else "other". Shares are
    of all follow-ups; n < 5 is marked insufficient.
  - Closes after the breach (R47: was a breach "un-breached" by the next
    verdict?). Per breached plan: the crossing session's close as % from
    invalidation = (close - invalidation_price) / invalidation_price x 100
    (at or below 0 = closed at or below the level); "closed at/below from
    the crossing": yes when any in-force session from the crossing session
    on (it included) closed at or below the level, else "unknown" when one
    of those closes is NaN or infinite, else no; the first such session's
    number, 0-based within the plan's horizon sessions like the crossing's
    "session #"; and the in-force sessions after the crossing (cached bars
    only, so an open plan's count runs to the latest bar).
  - Verdict price vs the breached level. Source: provenance.plan.price, the
    brief price (agents/plans.py brief_price(brief)) that plans.observe
    passed to classify / plan_says, whose own breach check compares only
    that price to the active plan's level. Per follow-up: (that price -
    the breached plan's invalidation_price) / invalidation_price x 100, and
    "below at verdict": yes when that price is at or below the breached
    plan's level, no when above, unknown when the price is missing or not
    finite. The level is always the breached plan's, even when the verdict
    was classified against a later plan (for example after a REVISE).
    Summary: follow-ups below at verdict over all follow-ups, and split by
    relation (FOLLOW, REVISE, INVALIDATE, NO_PLAN, then any other).
  - New story since the plan (R49: were breached plans replaced with looser
    plans without a new fact?). Source: the news_timeline record
    (agents/news_timeline.py), activity_feed rows with stage
    'news_timeline', matched on extra_json signal_id (stored as a JSON
    number, compared as text) and env = --env; the latest row when there
    are several. It covers every path (the story key above is set on event
    verdicts only). Per follow-up (a REVISE follow-up is the verdict that
    wrote the replacement plan, so its row is that plan's): the items with
    in_prompt true whose date_et is after the breached plan's created_at
    are "new stories in the prompt since the plan", and those with tone
    'neg' are counted too. Time granularity: date_et is a New York date
    (the stored item keeps no time of day) and it is the date of the
    story's newest logged copy (news_log.published_at, the time the
    headline was logged; build_record keeps the newest copy), so an item
    counts as new only when date_et is a later New York date than the
    plan's created_at. Items on the creation date are unordered against
    it: counted as "same day" and not as new. An item with n_copies above
    1 may have been first logged before its date_et; those new items are
    counted ("multi-copy") so the count can be read as an upper bound. The
    row holds the newest `cap` (10) stories of a 7-day window before the
    verdict, so a busy name can drop older new stories. Label: "new story"
    (n >= 1), "no new story" (0) or "no timeline record": no row, a row
    whose read is not "ok" or whose items are not a list, or a verdict
    (New York date) before the record started for its trigger path
    (provenance.trigger.path; TIMELINE_START: event and daily_scan from the
    2026-11-24 load, scheduled_review, earnings_review and
    plan_level_review from the 2026-12-03 load, red_flag_review from the
    2026-12-07 start). Story titles are never read into the records or
    printed; counts only. Summary: the label counts by relation, and the
    REVISEs that wrote a replacement plan with a new story in the prompt.

Plans of one ticker overlap and share bars, so they are not independent;
the per-plan table names them. SUPABASE_PORT must be 6543 (the transaction
pooler); one read-only transaction with a statement timeout, rolled back.
It does not read between 04:50 and 05:12 ET (the stack's start). db is
imported from the working directory when it holds a db.py (the live clone,
with its .env), else from beside this script; with no SUPABASE_HOST after
the import the readout stops before connecting. Imports: db,
scripts/plan_forward_readout.py (its pure helpers) and the standard library.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import subprocess
import sys
from collections import Counter
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
REQUIRED_PORT = "6543"
STATEMENT_TIMEOUT_MS = 60000
NY = ZoneInfo("America/New_York")
QUIET_START, QUIET_END = time(4, 50), time(5, 12)
DEFAULT_SINCE = "2026-10-28"
FOLLOWUP_N = 3
MIN_N = 5
SESSION_OPEN, SESSION_CLOSE = time(9, 30), time(16, 0)
BUCKETS = ("HOLD", "REVISE", "EXIT", "TRIM", "other")
SPLIT_RELATIONS = ("FOLLOW", "REVISE", "INVALIDATE", "NO_PLAN")
CROSS_STATES = ("crossed", "not crossed", "no sessions yet", "level past entry at creation",
                "level missing", "non-finite")
STORY_STATES = ("new key", "same key", "no key", "creator not found")
CREATOR_RELATIONS = ("NEW_PLAN", "SEEDED")
TIMELINE_STATES = ("new story", "no new story", "no timeline record")
# First New York date each trigger path has a news_timeline record (the
# loads that added it to config.NEWS_TIMELINE_PATHS).
TIMELINE_START = {"event": date(2026, 11, 24), "daily_scan": date(2026, 11, 24),
                  "scheduled_review": date(2026, 12, 3), "earnings_review": date(2026, 12, 3),
                  "plan_level_review": date(2026, 12, 3), "red_flag_review": date(2026, 12, 7)}
NOTE = ("Engineering diagnostic, not a study result. Record-only: no rule or threshold is "
        "applied; whether a follow-up loosened a plan without a new fact, and what that means "
        "for the plan logic, is Luke's.")


def _load_forward():
    """scripts/plan_forward_readout.py as a module, by path (no sys.path
    change wins over db_root: main inserts that after this load)."""
    spec = importlib.util.spec_from_file_location(
        "plan_forward_readout", os.path.join(HERE, "plan_forward_readout.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


PF = _load_forward()


def db_root(cwd: str | None = None) -> str:
    """The directory db is imported from: cwd when it holds a db.py, else
    this script's checkout."""
    cwd = os.getcwd() if cwd is None else cwd
    return cwd if os.path.isfile(os.path.join(cwd, "db.py")) else ROOT


def in_quiet_window(now: datetime) -> bool:
    t = now.astimezone(NY).time()
    return QUIET_START <= t < QUIET_END


def _fnum(v) -> float | None:
    """A finite float, or None."""
    if v is None or isinstance(v, bool):
        return None
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _iint(v) -> int | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def _in_force_sessions(plan: dict, bars: list[dict]) -> list[dict]:
    """The plan's horizon sessions on or before closed_at's New York date
    (all of them while the plan is open). Pure."""
    sess = PF.horizon_sessions(bars, plan["created_at"], plan.get("horizon_end"))
    closed = PF._aware(plan.get("closed_at"))
    closed_d = closed.astimezone(NY).date() if closed else None
    return [b for b in sess if closed_d is None or b["date"] <= closed_d]


def find_crossing(plan: dict, bars: list[dict]) -> dict:
    """{"state", "date", "index"} for one plan: the first in-force full
    session whose low is at or below invalidation_price (module docstring).
    index is 0-based within the plan's horizon sessions. Pure."""
    inv, entry = plan.get("invalidation_price"), plan.get("entry_price")
    none = {"date": None, "index": None}
    if not (PF._finite(inv) and PF._finite(entry)):
        return {"state": "non-finite", **none}
    inv, entry = PF._num(inv), PF._num(entry)
    if inv is None or not entry:
        return {"state": "level missing", **none}
    if inv >= entry:
        return {"state": "level past entry at creation", **none}
    in_force = _in_force_sessions(plan, bars)
    if not in_force:
        return {"state": "no sessions yet", **none}
    for i, b in enumerate(in_force):
        if not PF._finite(b.get("low")):
            return {"state": "non-finite", **none}
        if PF._hit(b, inv, True, "intraday"):
            return {"state": "crossed", "date": b["date"], "index": i}
    return {"state": "not crossed", **none}


def level_pct(value, level) -> float | None:
    """(value - level) / level x 100, 2 places; None when either is
    missing, non-finite or not positive. Pure."""
    v, lv = _fnum(value), _fnum(level)
    if v is None or lv is None or v <= 0 or lv <= 0:
        return None
    return round((v - lv) / lv * 100, 2)


def close_record(plan: dict, bars: list[dict], index: int) -> dict:
    """Closes from the crossing session (index, 0-based in the in-force
    sessions) on: the crossing close as % from invalidation, whether any
    of them closed at or below the level (yes / no / unknown) and the first
    such session number, and the in-force sessions after the crossing.
    Pure."""
    inv = _fnum(plan.get("invalidation_price"))
    in_force = _in_force_sessions(plan, bars)
    after = in_force[index:]
    out = {"cross_close_pct": level_pct(after[0].get("close"), inv) if after else None,
           "closed_below": "unknown", "first_close_below": None,
           "sessions_after": max(len(in_force) - index - 1, 0)}
    if inv is None or not after:
        return out
    unknown = False
    for i, b in enumerate(after, index):
        c = _fnum(b.get("close"))
        if c is None:
            unknown = True
        elif c <= inv:
            out.update(closed_below="yes", first_close_below=i)
            return out
    out["closed_below"] = "unknown" if unknown else "no"
    return out


def crossing_time(day: date, anchor: str) -> datetime:
    """The crossing session's 16:00 ET close ("close") or 09:30 ET open
    ("open"), in UTC. Pure."""
    t = SESSION_CLOSE if anchor == "close" else SESSION_OPEN
    return datetime.combine(day, t, tzinfo=NY).astimezone(timezone.utc)


def created_plan_id(v: dict) -> int | None:
    """The plan a verdict wrote: new_plan_id on a REVISE, plan_id on a
    NEW_PLAN or SEEDED, else None. Pure."""
    if v.get("relation") == "REVISE":
        return v.get("new_plan_id")
    if v.get("relation") in CREATOR_RELATIONS:
        return v.get("plan_id")
    return None


def creator_index(verdicts: list[dict]) -> dict:
    """{plan id: the earliest verdict that wrote it}. Pure."""
    out: dict = {}
    for v in sorted(verdicts, key=lambda v: (PF._aware(v["timestamp"]), v["signal_id"])):
        pid = created_plan_id(v)
        if pid is not None:
            out.setdefault(pid, v)
    return out


def next_verdicts(verdicts: list[dict], ticker: str, at: datetime,
                  n: int = FOLLOWUP_N) -> list[dict]:
    """The first n verdicts on ticker at or after `at`, by timestamp then
    id. Pure."""
    xs = [v for v in verdicts if v["ticker"] == ticker and PF._aware(v["timestamp"]) >= at]
    return sorted(xs, key=lambda v: (PF._aware(v["timestamp"]), v["signal_id"]))[:n]


def in_session_count(verdicts: list[dict], ticker: str, day: date) -> int:
    """Verdicts on ticker from 09:30 to 16:00 ET on day. Pure."""
    lo = datetime.combine(day, SESSION_OPEN, tzinfo=NY)
    hi = datetime.combine(day, SESSION_CLOSE, tzinfo=NY)
    return sum(1 for v in verdicts
               if v["ticker"] == ticker and lo <= PF._aware(v["timestamp"]) < hi)


def inval_pct(invalidation, price) -> float | None:
    """(invalidation / price - 1) x 100, 2 places; None when either is
    missing, non-finite or not positive. Pure."""
    i, p = _fnum(invalidation), _fnum(price)
    if i is None or p is None or i <= 0 or p <= 0:
        return None
    return round((i / p - 1) * 100, 2)


def story_state(follow_key, creator_found: bool, creator_key) -> str:
    """new key / same key / no key / creator not found (module docstring).
    Pure."""
    if not follow_key:
        return "no key"
    if not creator_found:
        return "creator not found"
    return "same key" if follow_key == creator_key else "new key"


def timeline_index(rows) -> dict:
    """{signal_id (int): extra} from (ts, extra_json) news_timeline rows,
    the latest row per signal id. extra_json may arrive as a dict or a JSON
    string. Pure."""
    best: dict = {}
    for ts, extra in rows or ():
        if isinstance(extra, str):
            try:
                extra = json.loads(extra)
            except ValueError:
                continue
        if not isinstance(extra, dict):
            continue
        sid = _iint(extra.get("signal_id"))
        if sid is None:
            continue
        prev = best.get(sid)
        if prev is None or PF._aware(ts) >= PF._aware(prev[0]):
            best[sid] = (ts, extra)
    return {k: v[1] for k, v in best.items()}


def new_story_record(extra, plan_created, verdict_ts, path) -> dict:
    """The news_timeline counts for one follow-up (module docstring): the
    label, why there is no record, and the counts of in-prompt items dated
    after the plan's creation date (all, tone neg, multi-copy) and on it.
    Titles are not read. Pure."""
    out = {"timeline": "no timeline record", "timeline_why": None, "new_stories": None,
           "new_neg": None, "new_multi_copy": None, "same_day": None}
    start = TIMELINE_START.get(path)
    vday = PF._aware(verdict_ts).astimezone(NY).date()
    if start is not None and vday < start:
        out["timeline_why"] = "predates record"
        return out
    if extra is None:
        out["timeline_why"] = "no row"
        return out
    items = extra.get("items")
    if extra.get("read") != "ok" or not isinstance(items, list):
        out["timeline_why"] = "row unreadable"
        return out
    cday = PF._aware(plan_created).astimezone(NY).date()
    new = same = neg = multi = 0
    for it in items:
        if not isinstance(it, dict) or it.get("in_prompt") is not True:
            continue
        try:
            d = date.fromisoformat(str(it.get("date_et")))
        except ValueError:
            continue
        if d == cday:
            same += 1
        elif d > cday:
            new += 1
            neg += it.get("tone") == "neg"
            multi += (_iint(it.get("n_copies")) or 0) > 1
    out.update(timeline="new story" if new else "no new story", new_stories=new, new_neg=neg,
               new_multi_copy=multi, same_day=same)
    return out


def bucket(v: dict) -> str:
    """REVISE when the relation is REVISE, else HOLD / EXIT / TRIM by the
    action label, else other. Pure."""
    if v.get("relation") == "REVISE":
        return "REVISE"
    a = (v.get("action") or "").upper()
    return a if a in ("HOLD", "EXIT", "TRIM") else "other"


def judged_against(v: dict, breached_id) -> str:
    """Which plan the follow-up's relation was judged against (audit
    2026-12-05-1523 #4): "breached" (provenance.plan.plan_id is the breached
    plan), "other_plan" (a later plan, usually the lower re-seed), "created"
    (a NEW_PLAN or SEEDED verdict: it wrote the plan, nothing was judged) or
    "none" (no plan id). Pure."""
    pid = v.get("plan_id")
    if pid is None:
        return "none"
    if v.get("relation") in CREATOR_RELATIONS:
        return "created"
    return "breached" if breached_id is not None and pid == breached_id else "other_plan"


def follow_record(v: dict, at: datetime, plans_by_id: dict, creator: dict | None,
                  level=None, timelines: dict | None = None, plan_created=None,
                  breached_id=None) -> dict:
    """One follow-up: labels, hours after the crossing time, new plan id
    and its invalidation %, story state, and its brief price vs the
    breached plan's level (module docstring). No price leaves. Pure."""
    lv, vp = _fnum(level), _fnum(v.get("price"))
    below = "unknown" if lv is None or vp is None else ("yes" if vp <= lv else "no")
    new_id = created_plan_id(v)
    new_plan = plans_by_id.get(new_id) if new_id is not None else None
    pct, basis = None, None
    if new_plan is not None:
        price, basis = v.get("price"), "verdict"
        if _fnum(price) is None:
            price, basis = new_plan.get("entry_price"), "entry"
        pct = inval_pct(new_plan.get("invalidation_price"), price)
        if pct is None:
            basis = None
    return {"signal_id": v["signal_id"],
            "hours_after": round((PF._aware(v["timestamp"]) - at).total_seconds() / 3600, 2),
            "action": v.get("action") or "none", "action_source": v.get("action_source") or "none",
            "relation": v.get("relation") or "none", "revise": v.get("relation") == "REVISE",
            "judged_plan_id": v.get("plan_id"), "judged": judged_against(v, breached_id),
            "new_plan_id": new_id, "new_plan_found": new_plan is not None,
            "new_inval_pct": pct, "pct_basis": basis,
            "story": story_state(v.get("story_key"), creator is not None,
                                 (creator or {}).get("story_key")),
            "bucket": bucket(v),
            "verdict_pct": level_pct(vp, lv), "below_at_verdict": below,
            **new_story_record((timelines or {}).get(v["signal_id"]),
                               plan_created if plan_created is not None else v["timestamp"],
                               v["timestamp"], v.get("path"))}


def analyse(plans: list[dict], bars: dict, verdicts: list[dict], plans_by_id: dict,
            anchor: str = "close", n: int = FOLLOWUP_N,
            timelines: dict | None = None) -> list[dict]:
    """One record per plan: crossing state and, when crossed, the next n
    verdicts as follow_record rows. Pure."""
    creators = creator_index(verdicts)
    out = []
    for p in plans:
        c = find_crossing(p, bars.get(p["ticker"], []))
        creator = creators.get(p["id"])
        rec = {"plan_id": p["id"], "ticker": p["ticker"], "source": p.get("source"),
               "status": p.get("status"),
               "created": PF._aware(p["created_at"]).astimezone(NY).strftime("%Y-%m-%d %H:%M"),
               "state": c["state"], "cross_date": c["date"].isoformat() if c["date"] else None,
               "cross_session": c["index"],
               "plan_inval_pct": inval_pct(p.get("invalidation_price"), p.get("entry_price")),
               "creator_id": creator["signal_id"] if creator else None,
               "creator_has_key": bool(creator and creator.get("story_key")),
               "in_session": None, "followups": [], "cross_close_pct": None,
               "closed_below": None, "first_close_below": None, "sessions_after": None}
        if c["state"] == "crossed":
            at = crossing_time(c["date"], anchor)
            if anchor == "close":
                rec["in_session"] = in_session_count(verdicts, p["ticker"], c["date"])
            rec.update(close_record(p, bars.get(p["ticker"], []), c["index"]))
            rec["followups"] = [follow_record(v, at, plans_by_id, creator,
                                              p.get("invalidation_price"), timelines,
                                              p["created_at"], breached_id=p["id"])
                                for v in next_verdicts(verdicts, p["ticker"], at, n)]
        out.append(rec)
    return out


def summary(recs: list[dict], n: int = FOLLOWUP_N) -> dict:
    """Counts for the summary section. Pure."""
    crossed = [r for r in recs if r["state"] == "crossed"]
    fu = [f for r in crossed for f in r["followups"]]
    return {"plans": len(recs), "states": Counter(r["state"] for r in recs),
            "breached": len(crossed), "breached_tickers": len({r["ticker"] for r in crossed}),
            "short": sum(len(r["followups"]) < n for r in crossed),
            "followups": len(fu), "distinct": len({f["signal_id"] for f in fu}),
            "creators_with_key": sum(r["creator_has_key"] for r in crossed),
            "buckets": Counter(f["bucket"] for f in fu),
            "actions": Counter(f["action"] for f in fu),
            "action_sources": Counter(f["action_source"] for f in fu),
            "relations": Counter(f["relation"] for f in fu),
            "stories": Counter(f["story"] for f in fu),
            "new_plans": sum(f["new_plan_id"] is not None for f in fu),
            "new_pcts": [f["new_inval_pct"] for f in fu if f["new_inval_pct"] is not None],
            "bucket_by_story": Counter((f["bucket"], f["story"]) for f in fu),
            "cross_close_below": sum(r["cross_close_pct"] is not None and r["cross_close_pct"] <= 0
                                     for r in crossed),
            "cross_close_known": sum(r["cross_close_pct"] is not None for r in crossed),
            "closed_below": Counter(r["closed_below"] for r in crossed),
            "below_at_verdict": Counter(f["below_at_verdict"] for f in fu),
            "below_by_relation": Counter((f["relation"], f["below_at_verdict"]) for f in fu),
            "relation_n": Counter(f["relation"] for f in fu),
            "relation_by_judged": Counter((f["relation"], f["judged"]) for f in fu),
            "timeline_by_relation": Counter((f["relation"], f["timeline"]) for f in fu),
            "timeline_why": Counter(f["timeline_why"] for f in fu if f["timeline_why"]),
            "new_neg": sum(f["new_neg"] or 0 for f in fu),
            "new_stories": sum(f["new_stories"] or 0 for f in fu),
            "new_multi": sum(f["new_multi_copy"] or 0 for f in fu),
            "revise_new_plans": Counter(f["timeline"] for f in fu
                                        if f["revise"] and f["new_plan_found"])}


def _share(k: int, n: int) -> str:
    if n < MIN_N:
        return f"{k} of {n} (insufficient)"
    return f"{k} of {n} ({k / n:.0%})"


def _cnt(c: Counter) -> str:
    return ", ".join(f"{k} {v}" for k, v in sorted(c.items(), key=lambda kv: (-kv[1], str(kv[0])))) or "none"


def _d(v) -> str:
    return "-" if v is None else str(v)


def _p(v) -> str:
    return "-" if v is None else f"{v:+.2f}"


def render(recs: list[dict], env: str, since: date, until: date, anchor: str, head: str,
           now: datetime, last_bar: date | None, n: int = FOLLOWUP_N) -> str:
    s = summary(recs, n)
    fu_n = s["followups"]
    lines = [f"# Plan breach follow-up readout ({env}, plans {since} to {until})", "",
             f"Generated {now.strftime('%Y-%m-%d %H:%M UTC')} at code {head}. {NOTE} "
             f"Crossing: first in-force full session with low at or below invalidation "
             f"(price_history daily bars, latest {last_bar or '-'}); crossing time = that "
             f"session's {'16:00 ET close' if anchor == 'close' else '09:30 ET open'}. "
             f"Follow-ups: the next {n} analyst verdicts on the ticker after it. Percent, "
             f"counts, ids, hours and labels only. n < {MIN_N} = insufficient.", "",
             "## Summary", "",
             f"Plans read: {s['plans']} (" + ", ".join(
                 f"{k} {s['states'].get(k, 0)}" for k in CROSS_STATES) + ").",
             f"Plans breached in force: {s['breached']} on {s['breached_tickers']} names; "
             f"with fewer than {n} follow-ups: {s['short']}; whose creator verdict has a story key: "
             f"{s['creators_with_key']}. Follow-ups: {fu_n} ({s['distinct']} distinct verdicts: "
             "plans of one name can have the same follow-ups, so they are not independent).", "",
             "| bucket | follow-ups |", "|---|---|"]
    for b in BUCKETS:
        lines.append(f"| {b} | {_share(s['buckets'].get(b, 0), fu_n)} |")
    lines += ["",
              f"Action labels: {_cnt(s['actions'])}. Label source: {_cnt(s['action_sources'])}.",
              f"Relations (provenance.plan.relation): {_cnt(s['relations'])}.",
              "Judged against (provenance.plan.plan_id vs the breached plan; 'other_plan' is "
              "usually the lower re-seed): " + (", ".join(
                  f"{r} {j} {k}" for (r, j), k in sorted(s["relation_by_judged"].items()))
                  or "none") + ".",
              f"Story key vs the plan's creator: " + ", ".join(
                  f"{k} {s['stories'].get(k, 0)}" for k in STORY_STATES) + ".",
              f"Follow-ups that wrote a new plan: {s['new_plans']}; new-plan invalidation % from "
              f"the price at the time: {PF.describe(s['new_pcts'])}.", "",
              "### Bucket by story key", "",
              "| bucket | " + " | ".join(STORY_STATES) + " |",
              "|---|" + "---:|" * len(STORY_STATES)]
    for b in BUCKETS:
        lines.append(f"| {b} | " + " | ".join(str(s["bucket_by_story"].get((b, k), 0))
                                               for k in STORY_STATES) + " |")
    br, cb = s["breached"], s["closed_below"]
    lines += ["", "### Closes after the breach and price at the next verdicts", "",
              f"Breached plans whose crossing session closed at or below the level: "
              f"{_share(s['cross_close_below'], br)} ({br - s['cross_close_known']} close unknown).",
              f"Breached plans with any in-force close at or below the level from the crossing on: "
              f"{_share(cb.get('yes', 0), br)} (no {cb.get('no', 0)}, unknown {cb.get('unknown', 0)}).",
              f"Follow-ups whose brief price (provenance.plan.price) was at or below the breached "
              f"level at verdict time: {_share(s['below_at_verdict'].get('yes', 0), fu_n)} "
              f"(no {s['below_at_verdict'].get('no', 0)}, unknown "
              f"{s['below_at_verdict'].get('unknown', 0)}).", "",
              "| relation | below at verdict | no | unknown |", "|---|---|---:|---:|"]
    rels = list(SPLIT_RELATIONS) + sorted(k for k in s["relation_n"] if k not in SPLIT_RELATIONS)
    for rel in rels:
        k = s["relation_n"].get(rel, 0)
        lines.append(f"| {rel} | {_share(s['below_by_relation'].get((rel, 'yes'), 0), k)} | "
                     f"{s['below_by_relation'].get((rel, 'no'), 0)} | "
                     f"{s['below_by_relation'].get((rel, 'unknown'), 0)} |")
    rv = s["revise_new_plans"]
    rv_n, rv_rec = sum(rv.values()), rv.get("new story", 0) + rv.get("no new story", 0)
    lines += ["", "### New story in the prompt since the plan (news_timeline)", "",
              f"Per follow-up: in-prompt news_timeline items dated (New York date of the newest "
              f"logged copy) after the breached plan's creation date; same-day items are unordered "
              f"and not counted. Follow-ups with no timeline record: "
              f"{sum(s['timeline_why'].values())} ({_cnt(s['timeline_why'])}). New stories counted: "
              f"{s['new_stories']} (tone neg {s['new_neg']}; with more than one logged copy, so "
              f"possibly first logged earlier: {s['new_multi']}).",
              f"REVISEs that wrote a replacement plan (new plan read): {rv_n}; with a new story in "
              f"the prompt since the breached plan: {_share(rv.get('new story', 0), rv_rec)} of those "
              f"with a record (no new story {rv.get('no new story', 0)}, no timeline record "
              f"{rv.get('no timeline record', 0)}).", "",
              "| relation | new story (of those with a record) | no new story | "
              "no timeline record |", "|---|---|---:|---:|"]
    tb = s["timeline_by_relation"]
    for rel in rels:
        k_new, k_no = tb.get((rel, "new story"), 0), tb.get((rel, "no new story"), 0)
        lines.append(f"| {rel} | {_share(k_new, k_new + k_no)} | {k_no} | "
                     f"{tb.get((rel, 'no timeline record'), 0)} |")
    lines += ["", "## Per breached plan", "",
              "| plan | name | source | status | created (ET) | inval % from entry | crossed | "
              "session # | creator verdict | creator key | in-session, unordered | follow-ups | "
              "crossing close % from inval | closed at/below from crossing | first close at/below "
              "session # | sessions after crossing |",
              "|---:|---|---|---|---|---:|---|---:|---:|---|---:|---:|---:|---|---:|---:|"]
    crossed = sorted((r for r in recs if r["state"] == "crossed"),
                     key=lambda r: (r["ticker"], r["created"], r["plan_id"]))
    for r in crossed:
        lines.append(f"| {r['plan_id']} | {r['ticker']} | {r['source']} | {r['status']} | "
                     f"{r['created']} | {_p(r['plan_inval_pct'])} | {r['cross_date']} | "
                     f"{r['cross_session']} | {r['creator_id'] or '-'} | "
                     f"{'yes' if r['creator_has_key'] else 'no'} | "
                     f"{'-' if r['in_session'] is None else r['in_session']} | "
                     f"{len(r['followups'])} | {_p(r['cross_close_pct'])} | {r['closed_below']} | "
                     f"{'-' if r['first_close_below'] is None else r['first_close_below']} | "
                     f"{r['sessions_after']} |")
    lines += ["", "## Follow-ups", "",
              "| plan | name | # | verdict | hours after | action | label source | relation | "
              "REVISE | new plan | new inval % | basis | story key | bucket | "
              "price % from breached inval | below at verdict | timeline | new stories | "
              "new neg | same day |",
              "|---:|---|---:|---:|---:|---|---|---|---|---:|---:|---|---|---|---:|---|---|---:|"
              "---:|---:|"]
    for r in crossed:
        for i, f in enumerate(r["followups"], 1):
            lines.append(f"| {r['plan_id']} | {r['ticker']} | {i} | {f['signal_id']} | "
                         f"{f['hours_after']:.2f} | {f['action']} | {f['action_source']} | "
                         f"{f['relation']} | {'yes' if f['revise'] else 'no'} | "
                         f"{f['new_plan_id'] if f['new_plan_id'] is not None else '-'}"
                         f"{'' if f['new_plan_found'] or f['new_plan_id'] is None else ' (not read)'} | "
                         f"{_p(f['new_inval_pct'])} | {f['pct_basis'] or '-'} | {f['story']} | "
                         f"{f['bucket']} | {_p(f['verdict_pct'])} | {f['below_at_verdict']} | "
                         f"{f['timeline']}"
                         f"{' (' + f['timeline_why'] + ')' if f['timeline_why'] else ''} | "
                         f"{_d(f['new_stories'])} | {_d(f['new_neg'])} | {_d(f['same_day'])} |")
    return "\n".join(lines).rstrip() + "\n"


_PLANS_SQL = """
SELECT id, ticker, status, source, created_at, closed_at, entry_price, invalidation_price,
       horizon_end
FROM trade_plans
WHERE created_at >= %(start)s AND (trading_env = %(env)s OR trading_env IS NULL)
"""

_VERDICTS_SQL = """
SELECT s.id, s.timestamp, s.symbol, s.signal, s.decision->>'final_action',
       s.decision->>'model_action', s.provenance->'plan'->>'relation',
       s.provenance->'plan'->>'new_plan_id', s.provenance->'plan'->>'plan_id',
       s.provenance->'plan'->>'price',
       s.provenance->'trigger'->'story_dedup'->>'story_key',
       s.provenance->'trigger'->>'path'
FROM signals s
WHERE s.symbol = ANY(%(tickers)s) AND s.timestamp >= %(vstart)s
  AND s.signal NOT IN %(non_analyst)s
  AND (s.trading_env = %(env)s
       OR (s.trading_env IS NULL AND COALESCE(s.reasoning, '') NOT LIKE %(degraded)s))
ORDER BY s.timestamp, s.id
"""

# extra_json signal_id is a JSON number; ->> gives its text.
_TIMELINE_SQL = """
SELECT ts, extra_json FROM activity_feed
WHERE stage = 'news_timeline' AND extra_json->>'signal_id' = ANY(%(sids)s)
  AND extra_json->>'env' = %(env)s
"""


def build_verdicts(raw) -> list[dict]:
    """One dict per verdict row; the price stays internal. Pure."""
    out = []
    for sid, ts, sym, sig, final, model, rel, new_id, pid, price, key, path in raw:
        action, src = ((final, "final_action") if final else (model, "model_action") if model
                       else (sig, "signal") if sig else (None, None))
        out.append({"signal_id": sid, "timestamp": ts, "ticker": sym, "action": action,
                    "action_source": src, "relation": rel, "new_plan_id": _iint(new_id),
                    "plan_id": _iint(pid), "price": _fnum(price), "story_key": key or None,
                    "path": path or None})
    return out


def main(argv=None, now: datetime | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default=DEFAULT_SINCE, help="YYYY-MM-DD, New York date")
    ap.add_argument("--until", help="YYYY-MM-DD, New York date, exclusive; default tomorrow")
    ap.add_argument("--env", default="live")
    ap.add_argument("--anchor", choices=("close", "open"), default="close",
                    help="crossing time: the crossing session's 16:00 ET close or 09:30 ET open")
    ap.add_argument("--out", help="write the markdown here instead of stdout")
    ap.add_argument("--json", help="also write the records (no prices) here")
    args = ap.parse_args(argv)
    now = now or datetime.now(timezone.utc)
    if os.getenv("SUPABASE_PORT", "") != REQUIRED_PORT:
        print(f"SUPABASE_PORT must be {REQUIRED_PORT} (the transaction pooler); not reading.",
              file=sys.stderr)
        return 2
    if in_quiet_window(now):
        print("04:50-05:12 ET is the stack's start; not reading.", file=sys.stderr)
        return 2
    try:
        since = date.fromisoformat(args.since)
        until = (date.fromisoformat(args.until) if args.until
                 else now.astimezone(NY).date() + timedelta(days=1))
    except ValueError:
        print("--since / --until must be YYYY-MM-DD.", file=sys.stderr)
        return 2
    if until <= since:
        print("--until must be after --since.", file=sys.stderr)
        return 2
    start = datetime.combine(since, time(0), tzinfo=NY)
    end = datetime.combine(until, time(0), tzinfo=NY)

    sys.path.insert(0, db_root())
    import db
    if not os.getenv("SUPABASE_HOST"):
        print(f"No SUPABASE_HOST after importing {getattr(db, '__file__', 'db')} (no .env beside "
              "it?); run with env -C ~/Desktop/trading_bot. Not connecting.", file=sys.stderr)
        return 2
    conn = db._get_conn()
    try:
        with conn.cursor() as cur:
            cur.execute("SET TRANSACTION READ ONLY")
            cur.execute("SET LOCAL statement_timeout = %s", (STATEMENT_TIMEOUT_MS,))
            cur.execute(_PLANS_SQL, {"start": start - timedelta(days=1), "env": args.env})
            cols = ("id", "ticker", "status", "source", "created_at", "closed_at",
                    "entry_price", "invalidation_price", "horizon_end")
            all_plans = [dict(zip(cols, row)) for row in cur.fetchall()]
            for p in all_plans:
                p["entry_price"] = PF._num(p["entry_price"])
                p["invalidation_price"] = PF._num(p["invalidation_price"])
            plans = [p for p in all_plans if start <= PF._aware(p["created_at"]) < end]
            tickers = sorted({p["ticker"] for p in plans})
            cur.execute("SELECT ticker, date, high, low, close FROM price_history "
                        "WHERE ticker = ANY(%s) AND date >= %s ORDER BY ticker, date",
                        (tickers, since - timedelta(days=7)))
            bars: dict = {}
            for t, d, h, l, c in cur.fetchall():
                if None in (h, l, c):
                    continue
                bars.setdefault(t, []).append({"date": d, "high": float(h), "low": float(l),
                                               "close": float(c)})
            cur.execute(_VERDICTS_SQL, {"tickers": tickers, "vstart": start - timedelta(days=1),
                                        "non_analyst": tuple(db._NON_ANALYST_SIGNALS),
                                        "env": args.env,
                                        "degraded": db.DEGRADED_SIGNAL_PREFIX + "%"})
            raw_verdicts = cur.fetchall()
            verdicts = build_verdicts(raw_verdicts)
            recs = analyse(plans, bars, verdicts, {p["id"]: p for p in all_plans}, args.anchor)
            sids = sorted({str(f["signal_id"]) for r in recs for f in r["followups"]}
                          | {str(r["creator_id"]) for r in recs if r["creator_id"] is not None})
            cur.execute(_TIMELINE_SQL, {"sids": sids, "env": args.env})
            timelines = timeline_index(cur.fetchall())
    finally:
        try:
            conn.rollback()
        finally:
            db._put_conn(conn)
    recs = analyse(plans, bars, verdicts, {p["id"]: p for p in all_plans}, args.anchor,
                   timelines=timelines)
    last_bar = max((b["date"] for bs in bars.values() for b in bs), default=None)
    try:
        head = subprocess.run(["git", "-C", HERE, "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True).stdout.strip()
    except Exception:
        head = ""
    text = render(recs, args.env, since, until, args.anchor, head or "unknown", now, last_bar)
    text += "\n" + PF._bar_qa().flag_line(bars) + "\n"
    if args.json:
        with open(args.json, "w") as f:
            json.dump({"generated": now.isoformat(), "code_version": head or "unknown",
                       "env": args.env, "since": since.isoformat(), "until": until.isoformat(),
                       "anchor": args.anchor, "note": NOTE, "plans": recs}, f, indent=1)
    if args.out:
        with open(args.out, "w") as f:
            f.write(text)
    else:
        print(text, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
