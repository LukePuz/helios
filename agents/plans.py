"""Trade plans, shadow only (roadmap 1; Luke 10-27, "plan, then follow it").

The analyst already writes most of a plan in every verdict (thesis, catalyst
and date, bull target, downside scenario, primary risk), but nothing kept it,
so each verdict re-decided from scratch. This keeps one active plan per
ticker in trade_plans and checks every later verdict against it:

  NEW_PLAN    an OPEN/ADD with no active plan wrote one
  SEEDED      a held position with no plan got one from its stop record
  FOLLOW      the verdict agrees with what the plan says now
  DIVERGE     the verdict disagrees (e.g. TRIM while the plan says hold)
  REVISE      an OPEN/ADD moved the target or invalidation by >= 10%, or the
              catalyst date: the plan is superseded by a new revision
              (recorded beside it: the old and new invalidation, whether it
              was lowered, and whether the price was within 1 ATR of the
              old one; _invalidation_record; whether any buy filled since
              the revised plan was written; _revise_execution_record)
  INVALIDATE  price is at or below the invalidation level (plan closed)
  NO_PLAN     no plan and nothing to build one from

The result goes in signals.provenance["plan"]. Nothing here reads the plan
back into the prompt or changes an order: plan-in-brief is a later,
default-off step.
"""
import logging
import re
from datetime import date, timedelta

log = logging.getLogger(__name__)

# How long a plan lives without a dated catalyst, by bucket (days).
_HORIZON_DAYS = {"Compounder": 180, "Accelerator": 90, "Moonshot": 60}
_CATALYST_GRACE_DAYS = 5      # a plan keyed to a catalyst runs this long past it
_REVISE_LEVEL_PCT = 0.10      # target/invalidation move that counts as a revision
_COALESCE_HOURS = 4           # FOLLOWs this close together add no decision

_PRICE_RE = re.compile(r"Current Price: \$([\d,]+(?:\.\d+)?)")
# A per-share price, not "$2B" or "$40 million" (professor M94).
_DOLLAR_RE = re.compile(r"\$\s?(\d[\d,]*(?:\.\d+)?)(?![\d,]*\d)(?!\.\d)(?!\s*(?:[BMKT]\b|bn|mn|billion|million|thousand|trillion))", re.I)

_BUY, _HOLD, _SELL = "buy", "hold", "sell"
_DIRECTION = {"OPEN": _BUY, "ADD": _BUY, "HOLD": _HOLD, "WATCH": _HOLD, "PASS": _HOLD,
              "TRIM": _SELL, "EXIT": _SELL}


def brief_price(brief: str) -> float | None:
    m = _PRICE_RE.search(brief or "")
    return float(m.group(1).replace(",", "")) if m else None


def _dollars(text) -> float | None:
    if isinstance(text, (int, float)):
        return float(text) if text > 0 else None
    m = _DOLLAR_RE.search(str(text or ""))
    try:
        v = float(m.group(1).replace(",", "")) if m else None
        return v if v else None
    except ValueError:
        return None


def _catalyst_date(text) -> date | None:
    """YYYY-MM-DD, or YYYY-MM read as that month's last day."""
    s = str(text or "")
    m = re.search(r"(\d{4})-(\d{2})-(\d{2})", s)
    try:
        if m:
            return date(int(m[1]), int(m[2]), int(m[3]))
        m = re.search(r"(\d{4})-(\d{2})(?!\d)", s)
        if m:
            nxt = date(int(m[1]) + (m[2] == "12"), int(m[2]) % 12 + 1, 1)
            return nxt - timedelta(days=1)
    except ValueError:
        pass
    return None


def plan_from_verdict(ticker: str, parsed: dict, conviction: int, price: float,
                      today: date) -> dict:
    """A plan from the analyst's own fields. Invalidation falls back to the
    stated downside percent when downside_scenario has no dollar figure."""
    val = parsed.get("valuation") or {}
    cat = parsed.get("catalyst") or {}
    gap = parsed.get("expectation_gap") or {}
    target = _dollars(val.get("bull_case_target"))
    invalid = _dollars(val.get("downside_scenario"))
    if invalid is None and isinstance(parsed.get("expected_downside_pct"), (int, float)):
        invalid = round(price * (1 + parsed["expected_downside_pct"] / 100), 2)
    if invalid is not None and invalid >= price:
        invalid = None          # a "downside" above the price isn't an invalidation level
    if target is not None and target <= price:
        target = None
    cdate = _catalyst_date(cat.get("date"))
    bucket = parsed.get("thesis_bucket")
    if cdate and cdate >= today:
        horizon = cdate + timedelta(days=_CATALYST_GRACE_DAYS)
    else:
        horizon = today + timedelta(days=_HORIZON_DAYS.get(bucket, 90))
    return {
        "ticker": ticker, "source": "analyst", "bucket": bucket, "conviction": conviction,
        "entry_price": price, "invalidation_price": invalid, "target_price": target,
        "catalyst_event": (cat.get("event") or "")[:300] or None, "catalyst_date": cdate,
        "horizon_end": horizon, "thesis": (parsed.get("thesis_summary") or "")[:500] or None,
        "primary_risk": (gap.get("primary_risk") or "")[:300] or None, "revision": 0,
    }


def plan_says(plan: dict, price: float | None, today: date, held: bool) -> tuple[str, str]:
    """What the plan calls for now: (direction, why)."""
    if price is not None and plan.get("invalidation_price") and price <= plan["invalidation_price"]:
        return _SELL, "price at or below invalidation"
    if price is not None and plan.get("target_price") and price >= plan["target_price"]:
        return _SELL, "target reached"
    if plan.get("horizon_end") and today > plan["horizon_end"]:
        return _HOLD, "plan expired: review"
    if held:
        return _HOLD, "within plan"
    entry = plan.get("entry_price")
    if price is not None and entry and price <= entry * 1.05:
        return _BUY, "within 5% of the plan entry"
    return _HOLD, "above the plan entry"


def _moved(old, new) -> bool:
    return bool(old and new and abs(new - old) / old >= _REVISE_LEVEL_PCT)


def _month_end(d: date) -> bool:
    return (d + timedelta(days=1)).day == 1


_CLUSTER_EVENT_TEXT = "sector_earnings_cluster"   # the brief's name for a sector cluster event


def _revise_triggers(plan: dict, new: dict) -> dict:
    """Log-only: which REVISE conditions fired ("target", "invalidation",
    "catalyst_date"), and catalyst_month_only_pair, true when the catalyst
    date is the only trigger and the two dates share a month with one of
    them on the month's last day: a cheap flag for a month-only "YYYY-MM"
    (read as the last day by _catalyst_date) against an exact date.
    catalyst_month_only_cluster_excluded (audit 2026-11-26 08:53 #3, XLK's
    11-30 cluster): True when the flag fired and its month-end date is a
    sector_earnings_cluster's exact date (that side's catalyst_event names
    one), so the pair is not month-only; the flag itself is unchanged, and
    the corrected flag is catalyst_month_only_pair AND NOT this. It
    decides nothing; the REVISE rule in classify is unchanged."""
    fired = []
    if _moved(plan.get("target_price"), new.get("target_price")):
        fired.append("target")
    if _moved(plan.get("invalidation_price"), new.get("invalidation_price")):
        fired.append("invalidation")
    a, b = plan.get("catalyst_date"), new.get("catalyst_date")
    if a and b and a != b:
        fired.append("catalyst_date")
    pair = bool(fired == ["catalyst_date"] and (a.year, a.month) == (b.year, b.month)
                and (_month_end(a) or _month_end(b)))
    # Two different dates in one month: at most one is the month's last day.
    end_side = (plan if _month_end(a) else new) if pair else None
    excluded = bool(end_side is not None
                    and _CLUSTER_EVENT_TEXT in str(end_side.get("catalyst_event") or ""))
    return {"revise_triggers": fired, "catalyst_month_only_pair": pair,
            "catalyst_month_only_cluster_excluded": excluded}


def _add_plan_record(plan: dict, action: str, says: str, price: float | None) -> dict:
    """Log-only, on OPEN/ADD verdicts: add_under_hold_plan (an ADD while the
    plan says hold, which classify counts as FOLLOW, "adding within plan"),
    the plan's add_trigger (None on plans without a ladder, and on
    held_seed plans seeded before the 1135 load), and price_vs_add_trigger_pct, the verdict's price over it in
    percent. Nothing here sets the relation."""
    trig = plan.get("add_trigger")
    trig = float(trig) if trig is not None else None
    return {"add_under_hold_plan": action == "ADD" and says == _HOLD,
            "add_trigger": trig,
            "price_vs_add_trigger_pct": (round((price - trig) / trig * 100, 2)
                                         if trig and price is not None else None)}


_INVALIDATION_RECORD_KEYS = ("invalidation_prev", "invalidation_new", "invalidation_loosened",
                             "add_near_invalidation", "price_vs_prev_invalidation_atr", "ladder_atr")


def _invalidation_record(plan: dict, new: dict, price, atr) -> dict:
    """Log-only, on an OPEN/ADD that revises the plan: invalidation_prev
    (the plan's level) and invalidation_new (the revision's);
    invalidation_loosened, True when the new level is lower (plans are
    long), None when either is missing; add_near_invalidation, the
    verdict's price within 1 ATR of the previous level, None when the ATR,
    the price or that level is unknown; price_vs_prev_invalidation_atr, the
    price's distance above that level in ATRs; and ladder_atr, the trade
    ladder's ATR(14) used. Nothing here sets the relation. Never raises."""
    try:
        prev, new_inv = _num(plan.get("invalidation_price")), _num(new.get("invalidation_price"))
        prev = prev if prev and prev > 0 else None
        new_inv = new_inv if new_inv and new_inv > 0 else None
        p, a = _num(price), _num(atr)
        p = p if p and p > 0 else None
        a = a if a and a > 0 else None
        near = p is not None and a is not None and prev is not None
        return {"invalidation_prev": prev, "invalidation_new": new_inv,
                "invalidation_loosened": (new_inv < prev) if prev and new_inv else None,
                "add_near_invalidation": (abs(p - prev) <= a) if near else None,
                "price_vs_prev_invalidation_atr": round((p - prev) / a, 3) if near else None,
                "ladder_atr": a}
    except Exception as e:
        log.debug(f"plan {plan.get('id') if isinstance(plan, dict) else None} "
                  f"invalidation record failed: {e}")
        return {**{k: None for k in _INVALIDATION_RECORD_KEYS},
                "invalidation_record_error": type(e).__name__}


_BREACH_REASON = "price at or below invalidation"   # the INVALIDATE close_reason
_RESEED_READ_TIMEOUT_MS = 500


def _iso(v):
    return v.isoformat() if hasattr(v, "isoformat") else v


def _rel(level, entry) -> float | None:
    lv, en = _num(level), _num(entry)
    return round(lv / en, 4) if lv and en and lv > 0 and en > 0 else None


def _horizon_record(plan: dict, today: date) -> dict:
    """Log-only, on a plan this verdict writes (NEW_PLAN, SEEDED, a REVISE's
    new revision): which branch of plan_from_verdict set its horizon_end
    (audit 11-22 04:56 #3c). horizon_basis "catalyst" (a catalyst dated
    today or later: the date plus _CATALYST_GRACE_DAYS) or "bucket_default"
    (no catalyst date, or one before today: the bucket's days from today);
    catalyst_on_or_before_today (None with no catalyst date);
    catalyst_days_from_today (negative when past); horizon_days, horizon_end
    less today. born_past_catalyst (audit 2026-11-26 08:53 #4): the plan is
    written with a catalyst date before today, its birth day (None with no
    catalyst date); level_hits fires catalyst_passed on such a plan at its
    first market-hours check. Nothing here changes the horizon. Never
    raises."""
    try:
        cdate, end = plan.get("catalyst_date"), plan.get("horizon_end")
        return {"horizon_basis": "catalyst" if cdate and cdate >= today else "bucket_default",
                "catalyst_on_or_before_today": (cdate <= today) if cdate else None,
                "catalyst_days_from_today": (cdate - today).days if cdate else None,
                "horizon_days": (end - today).days if end else None,
                "born_past_catalyst": (cdate < today) if cdate else None}
    except Exception as e:
        return {"horizon_basis": None, "horizon_record_error": type(e).__name__}


def plan_born_past_catalyst(plan: dict) -> bool | None:
    """Log-only, for PLAN_LEVEL_HIT rows: the plan's catalyst_date is before
    its created_at's ET date (as _horizon_record's born_past_catalyst at
    birth). None without either, or on anything unreadable. Never raises."""
    try:
        from zoneinfo import ZoneInfo
        cdate, created = plan.get("catalyst_date"), plan.get("created_at")
        if not cdate or not created:
            return None
        return cdate < created.astimezone(ZoneInfo("America/New_York")).date()
    except Exception:
        return None


def _revise_execution_record(ticker: str, plan: dict, now) -> dict:
    """Log-only, on a REVISE (config PLAN_KEYS_RECORD_ENABLED; off, {}): what
    the plan being revised had behind it (audit 2256, roadmap 04fc: most of
    NVDA's revisions come from ADD verdicts that never filled). One read
    (db.buy_trades_since). When to revise is unchanged. Never raises.

    revise_from_unexecuted: True when no BUY trades row on the ticker was
    written after the revised plan's created_at, up to now; False when one
    was; None when not checked (revise_fill_check says why: "no_created_at"
    or "error:<class>"). buys_since_plan is the read ({"n", "last_trade_id",
    "last_recorded_at"}, or None with no buy). catalyst_date_before_created:
    the revised plan's catalyst_date is earlier than its created_at's ET
    date (None without either); revised_plan_created_date is that date."""
    try:
        import config
        if not getattr(config, "PLAN_KEYS_RECORD_ENABLED", False):
            return {}
        from zoneinfo import ZoneInfo
        created, cdate = plan.get("created_at"), plan.get("catalyst_date")
        made = created.astimezone(ZoneInfo("America/New_York")).date() if created else None
        out = {"revise_from_unexecuted": None, "buys_since_plan": None,
               "revise_fill_check": "no_created_at",
               "catalyst_date_before_created": (cdate < made) if cdate and made else None,
               "revised_plan_created_date": made.isoformat() if made else None}
        if created:
            try:
                import db
                buys = db.buy_trades_since(ticker, created, now)
                out.update(revise_from_unexecuted=buys is None, buys_since_plan=buys,
                           revise_fill_check="ok")
            except Exception as e:
                out["revise_fill_check"] = f"error:{type(e).__name__}"
        return out
    except Exception as e:
        return {"revise_fill_check": f"error:{type(e).__name__}"}


def _reseed_record(ticker: str, plan: dict, stop: dict | None, held: bool, now) -> dict:
    """Log-only, on a NEW_PLAN or SEEDED plan (config
    PLAN_RESEED_RECORD_ENABLED; off, {}): whether the ticker's previous plan
    was closed by an invalidation breach while the position held now was
    already open, so a breach followed by a re-seed doesn't read as an
    unrelated new plan (audit 11-22 04:56 #1). One read
    (db.last_closed_plan, capped at 500 ms); on its failure the flag is
    None. Changes nothing. Never raises.

    reseeded_after_invalidate: True when the previous plan's close_reason is
    the INVALIDATE one, the position is held (a stop row) and was opened at
    or before the breach, and hours_since_breach is within
    PLAN_RESEED_WINDOW_HOURS (None: no window); None when the read failed or
    the stop row has no opened_at; else False.
    reseed: status ("ok", "no_previous_plan", "error:<class>"),
    prev_plan_id, prev_plan_source, prev_close_reason,
    prev_invalidation_rel and new_invalidation_rel (each plan's level over
    its own entry; no prices), new_vs_prev_invalidation (new level over the
    previous one, less 1), breach_at (the INVALIDATE verdict's time, so the
    price may have crossed earlier, between verdicts), breach_basis,
    hours_since_breach, held, position_open_at_breach, window_hours,
    read_ms."""
    try:
        import time
        import config
        import db
        if not getattr(config, "PLAN_RESEED_RECORD_ENABLED", False):
            return {}
        window = getattr(config, "PLAN_RESEED_WINDOW_HOURS", None)
        rec = {"status": "ok", "prev_plan_id": None, "prev_plan_source": None,
               "prev_close_reason": None, "prev_invalidation_rel": None,
               "new_invalidation_rel": _rel(plan.get("invalidation_price"), plan.get("entry_price")),
               "new_vs_prev_invalidation": None, "breach_at": None,
               "breach_basis": "invalidate_verdict", "hours_since_breach": None,
               "held": held, "position_open_at_breach": None, "window_hours": window,
               "read_ms": None}
        t0 = time.monotonic()
        try:
            prev = db.last_closed_plan(ticker, timeout_ms=_RESEED_READ_TIMEOUT_MS)
        except Exception as e:
            rec.update(status=f"error:{type(e).__name__}",
                       read_ms=round((time.monotonic() - t0) * 1000, 1))
            return {"reseeded_after_invalidate": None, "reseed": rec}
        rec["read_ms"] = round((time.monotonic() - t0) * 1000, 1)
        if prev is None:
            rec["status"] = "no_previous_plan"
            return {"reseeded_after_invalidate": False, "reseed": rec}
        prev_inv, new_inv = _num(prev.get("invalidation_price")), _num(plan.get("invalidation_price"))
        rec.update(prev_plan_id=prev.get("id"), prev_plan_source=prev.get("source"),
                   prev_close_reason=prev.get("close_reason"),
                   prev_invalidation_rel=_rel(prev_inv, prev.get("entry_price")),
                   new_vs_prev_invalidation=(round(new_inv / prev_inv - 1, 4)
                                             if prev_inv and new_inv and prev_inv > 0 else None))
        breach = prev.get("closed_at") if prev.get("close_reason") == _BREACH_REASON else None
        if breach is None:
            return {"reseeded_after_invalidate": False, "reseed": rec}
        hours = round((now - breach).total_seconds() / 3600, 2)
        opened = (stop or {}).get("opened_at")
        open_at = (opened <= breach) if held and opened is not None else None
        rec.update(breach_at=_iso(breach), hours_since_breach=hours,
                   position_open_at_breach=open_at)
        if not held or open_at is False or (window is not None and hours > window):
            flag = False
        else:
            flag = open_at        # True, or None when opened_at is unknown
        return {"reseeded_after_invalidate": flag, "reseed": rec}
    except Exception as e:
        log.debug(f"[{ticker}] reseed record failed: {e}")
        return {"reseeded_after_invalidate": None,
                "reseed": {"status": f"error:{type(e).__name__}"}}


def _breach_context_record(ticker: str, price, stop: dict | None, held: bool, now) -> dict:
    """Record only (config PLAN_BREACH_CONTEXT_RECORD_ENABLED; off or not
    held: {}), on a held name's plan rows (relation, NEW_PLAN and SEEDED):
    whether the price is at or below the invalidation of plans a breach
    closed while this position was open (audits 2026-12-05-1123 #2 and
    1323 #2-#3). A breach closes the plan and the next verdict is judged
    against, or seeds, a lower one, so plan_required alone reads "none"
    below a line that already broke. Each breach re-seeds lower, so the
    newest broken line is also the lowest: both ends are recorded, and which
    one a readout uses is Luke's metric. One read (db.breached_plans_since
    the position's opened_at, capped at 500 ms). Changes nothing. Never
    raises.

    below_breached_level / breached_level_gap_pct: against the newest
    breach-closed plan in this position; below_first_breached_level /
    first_breached_level_gap_pct: against the oldest. True / False, gap in
    percent (price over that invalidation, less 1); None when there is no
    breach in this position, opened_at is unknown, or the read failed.
    n_breaches_in_position: count (None when unread).
    breach_context: status ("ok", "no_breach", "no_opened_at", "no_price",
    "error:<class>"), breached_plan_id, first_breached_plan_id, breach_at
    (newest), hours_since_breach, read_ms."""
    try:
        import time
        import config
        import db
        if not held or not getattr(config, "PLAN_BREACH_CONTEXT_RECORD_ENABLED", False):
            return {}
        rec = {"status": "ok", "breached_plan_id": None, "first_breached_plan_id": None,
               "breach_at": None, "hours_since_breach": None, "read_ms": None}
        out = {"below_breached_level": None, "breached_level_gap_pct": None,
               "below_first_breached_level": None, "first_breached_level_gap_pct": None,
               "n_breaches_in_position": None, "breach_context": rec}
        opened = (stop or {}).get("opened_at")
        if opened is None:
            rec["status"] = "no_opened_at"
            return out
        t0 = time.monotonic()
        try:
            got = db.breached_plans_since(ticker, opened, timeout_ms=_RESEED_READ_TIMEOUT_MS,
                                          close_reason=_BREACH_REASON)
        except Exception as e:
            rec.update(status=f"error:{type(e).__name__}",
                       read_ms=round((time.monotonic() - t0) * 1000, 1))
            return out
        rec["read_ms"] = round((time.monotonic() - t0) * 1000, 1)
        out["n_breaches_in_position"] = int(got.get("n") or 0)
        last, first = got.get("last"), got.get("first")
        if not out["n_breaches_in_position"] or last is None or first is None:
            rec["status"] = "no_breach"
            return out
        breach = last["closed_at"]
        rec.update(breached_plan_id=last.get("id"), first_breached_plan_id=first.get("id"),
                   breach_at=_iso(breach),
                   hours_since_breach=round((now - breach).total_seconds() / 3600, 2))
        px = _num(price)
        inv, inv1 = _num(last.get("invalidation_price")), _num(first.get("invalidation_price"))
        if px is None or not inv or inv <= 0:
            rec["status"] = "no_price"
            return out
        out["below_breached_level"] = px <= inv
        out["breached_level_gap_pct"] = round((px / inv - 1) * 100, 2)
        if inv1 and inv1 > 0:
            out["below_first_breached_level"] = px <= inv1
            out["first_breached_level_gap_pct"] = round((px / inv1 - 1) * 100, 2)
        return out
    except Exception as e:
        log.debug(f"[{ticker}] breach context record failed: {e}")
        return {"below_breached_level": None, "breached_level_gap_pct": None,
                "below_first_breached_level": None, "first_breached_level_gap_pct": None,
                "n_breaches_in_position": None,
                "breach_context": {"status": f"error:{type(e).__name__}"}}


# "plan expired: review" has no entry: observe() closes an expired plan before
# classify runs, so that reason never reaches a live relation (audit
# 2026-12-05-1123 #2). "target reached" means a trim only on a held name.
_PLAN_REQUIRED = {"price at or below invalidation": "exit_review",
                  "target reached": "trim_review"}


def classify(plan: dict, action: str, new: dict | None, price: float | None,
             today: date, held: bool) -> dict:
    """Relation of one verdict to an active plan. `new` is the plan this
    verdict would write (OPEN/ADD only), used to detect a revision.
    OPEN/ADD verdicts also carry _add_plan_record's log-only keys, on every
    relation; a failure there drops them, never the relation."""
    says, why = plan_says(plan, price, today, held)
    out = {"plan_id": plan["id"], "plan_says": says, "plan_why": why,
           "verdict_dir": _DIRECTION.get(action, _HOLD),
           # Record only (audit 2026-12-05-0923 #2): whether the plan called
           # for an action at all, so FOLLOW inside the band (the default)
           # can be told from following a required exit, trim or review.
           "plan_required": ("none" if why == "target reached" and not held
                             else _PLAN_REQUIRED.get(why, "none"))}
    if action in ("OPEN", "ADD"):
        try:   # log-only: a surprise here must not cost the observation
            out.update(_add_plan_record(plan, action, says, price))
        except Exception as e:
            log.warning(f"plan {plan.get('id')} add record failed: {e}")
    if why == "price at or below invalidation":
        out["relation"] = "INVALIDATE"
        # Log-only (audit 2026-11-08 21:30 #3g): a buy below the plan's own
        # invalidation is the contradiction a plan should record.
        out["action"] = action
        out["buy_below_invalidation"] = action in ("OPEN", "ADD")
        return out
    if new and action in ("OPEN", "ADD") and (
            _moved(plan.get("target_price"), new.get("target_price"))
            or _moved(plan.get("invalidation_price"), new.get("invalidation_price"))
            or (plan.get("catalyst_date") and new.get("catalyst_date")
                and plan["catalyst_date"] != new["catalyst_date"])):
        out["relation"] = "REVISE"
        try:   # log-only: a surprise here must not cost the observation
            out.update(_revise_triggers(plan, new))
        except Exception as e:
            log.warning(f"plan {plan.get('id')} revise_triggers failed: {e}")
        return out
    agree = (out["verdict_dir"] == says
             or (says == _BUY and out["verdict_dir"] == _HOLD)   # waiting is allowed
             or (says == _HOLD and out["verdict_dir"] == _BUY and held))  # adding within plan
    out["relation"] = "FOLLOW" if agree else "DIVERGE"
    if agree:   # record only: which rule made it FOLLOW
        d = out["verdict_dir"]
        out["follow_basis"] = ("default_hold" if d == says == _HOLD
                               else "exact" if d == says
                               else "wait_allowed" if says == _BUY
                               else "add_within")
    return out


def _would_revise(plan: dict, parsed: dict, conviction: int, price: float, today: date,
                  ticker: str) -> dict:
    """Log-only (audit A1031-0053-1a): REVISE needs an OPEN/ADD, and held
    names get almost only HOLDs, so their plans never revise. This says
    whether this verdict's own levels moved enough that an OPEN/ADD would
    have revised the plan. A held_seed plan's invalidation is the stop, not
    a model level, so only its target and catalyst date are compared."""
    cand = plan_from_verdict(ticker, parsed, conviction, price, today)
    why = []
    if _moved(plan.get("target_price"), cand.get("target_price")):
        why.append("target")
    if plan.get("source") != "held_seed" and _moved(plan.get("invalidation_price"),
                                                    cand.get("invalidation_price")):
        why.append("invalidation")
    if plan.get("catalyst_date") and cand.get("catalyst_date") \
            and plan["catalyst_date"] != cand["catalyst_date"]:
        why.append("catalyst_date")
    return {"would_revise": bool(why), "would_revise_why": why}


def _amendment_record(plan: dict, parsed: dict, conviction: int, price: float, today: date,
                      ticker: str, action: str, why: list) -> dict:
    """Record only (config PLAN_AMENDMENT_RECORD_ENABLED; off, {}), on a
    non-OPEN/ADD verdict whose would_revise is True (so a held name, against
    an active plan, relation not REVISE or INVALIDATE): the dated amendment
    that verdict would make to the plan, since only an OPEN/ADD can REVISE
    (audit 2026-11-27-1053 #2; plan-identity-design.md option A4, as a
    record). Changes no relation, plan_says, stored plan, level or gate.

    amendment: {"status": "ok", "plan_id", "verdict_seq", "as_of_date" (the
    ET trading date, ISO), "action", "fields" (would_revise_why: "target",
    "invalidation", "catalyst_date"), "catalyst_date_new" and
    "catalyst_date_plan" (ISO dates, when the catalyst date moved),
    "target_vs_plan_pct" and "invalidation_vs_plan_pct" (this verdict's
    level over the plan's current one, less 1, in percent, 2 places, when
    that field moved)}; each is None when its field did not move. No prices.
    A field can be listed with a None percent: _num reads a level of 1e6 or
    more (or NaN) as None, while _moved compares the raw values.

    verdict_seq is the plan row's verdicts_seen + 1 (read before this
    verdict's touch_plan): this verdict's ordinal on the plan, not an
    amendment count. The verdict that creates a plan (NEW_PLAN, SEEDED, a
    REVISE's new revision) never touches the new row and verdicts_seen
    starts at 0, so verdict_seq 1 is the first verdict after the plan was
    created. It can skip a number when touch_plan's UPDATE fails (that
    failure is only logged), and it is None without verdicts_seen. The
    analysis path holds no per-ticker lock, so two verdicts on one ticker
    that overlap can share a verdict_seq; a readout breaks ties by the
    signals row's timestamp. An amendment sequence is a readout's job: rank
    the amendment rows by verdict_seq (then timestamp) per plan_id. Every
    amending verdict is recorded as seen, so a HOLD repeating the same moved
    catalyst date is another row; whether a repeat counts is a readout or
    definition choice.

    No read. Never raises: on a failure, {"amendment": {"status":
    "error:<class>"}}."""
    try:
        import config
        if not getattr(config, "PLAN_AMENDMENT_RECORD_ENABLED", False):
            return {}
        fields = list(why or [])
        cand = plan_from_verdict(ticker, parsed, conviction, price, today)
        seen_n = plan.get("verdicts_seen")
        seq = int(seen_n) + 1 if isinstance(seen_n, (int, float)) and not isinstance(seen_n, bool) \
            else None

        def pct(key):
            old, new = _num(plan.get(key)), _num(cand.get(key))
            return round((new / old - 1) * 100, 2) if old and new and old > 0 else None

        moved_cat = "catalyst_date" in fields
        return {"amendment": {
            "status": "ok", "plan_id": plan.get("id"), "verdict_seq": seq,
            "as_of_date": today.isoformat(), "action": action, "fields": fields,
            "catalyst_date_new": _iso(cand.get("catalyst_date")) if moved_cat else None,
            "catalyst_date_plan": _iso(plan.get("catalyst_date")) if moved_cat else None,
            "target_vs_plan_pct": pct("target_price") if "target" in fields else None,
            "invalidation_vs_plan_pct": (pct("invalidation_price") if "invalidation" in fields
                                         else None)}}
    except Exception as e:
        log.debug(f"[{ticker}] amendment record failed: {e}")
        return {"amendment": {"status": f"error:{type(e).__name__}"}}


_LADDER_SNAPSHOT_KEYS = ("ladder_snapshot", "ladder_snapshot_status")
_LADDER_UNREAD = object()   # _with_levels' default: it reads the ladder itself


_PRICE_BASIS_KEYS = ("quote_vs_ladder_close_pct", "quote_session")


def _quote_session(now) -> str | None:
    """market_data.market_session's label for now, from market_calendar (no
    broker import): "rth" (09:30 to the close, inclusive), "pre_open",
    "after_close" or "closed_day" (weekend or full holiday); None without a
    timezone-aware datetime or past market_calendar.CALENDAR_LAST_YEAR
    (where market_session still labels). At exactly the close (16:00:00, or
    13:00:00 on an early-close day) this is "rth" while observe's
    session_open is False: each follows its source (market_session counts
    the close in, market_calendar.is_regular_session leaves it out). Never
    raises."""
    try:
        from zoneinfo import ZoneInfo
        import market_calendar as mc
        if now.tzinfo is None:
            return None
        et = now.astimezone(ZoneInfo("America/New_York"))
        day, t = et.date(), et.time()
        if day.year > mc.CALENDAR_LAST_YEAR:
            return None
        if et.weekday() >= 5 or day in mc.NYSE_HOLIDAYS:
            return "closed_day"
        if t < mc.RTH_OPEN:
            return "pre_open"
        close = mc.EARLY_CLOSE if day in mc.NYSE_EARLY_CLOSES else mc.RTH_CLOSE
        return "rth" if t <= close else "after_close"
    except Exception:
        return None


def _price_basis_record(ladder: dict | None, price, now) -> dict:
    """The price basis of a verdict's ladder-relative record (eng-candidates
    2026-11-27 #3; plan-identity-design.md's R list): quote_vs_ladder_close_pct,
    (price / the ladder row's current_price - 1) x 100, 2 places, where the
    price is the verdict's (the brief's live quote) and current_price is the
    last close the nightly ladder build read (trade_ladder; None when either
    is missing, zero or non-finite); quote_session, _quote_session(now) at
    the verdict's time (not the quote's own time). No read, no price stored.
    Never raises."""
    out = {k: None for k in _PRICE_BASIS_KEYS}
    try:
        out["quote_session"] = _quote_session(now) if now is not None else None
        p, c = _num(price), _num((ladder or {}).get("current_price"))
        if p and c and p > 0 and c > 0:
            out["quote_vs_ladder_close_pct"] = round((p / c - 1) * 100, 2)
    except Exception:
        pass
    return out


def _ladder_snapshot_record(ladder: dict | None, price, error: Exception | None = None,
                            now=None) -> dict:
    """Record only (config PLAN_EDGE_RECORD_ENABLED; off, {}), for the plan
    observation of the verdict that writes a plan (NEW_PLAN, SEEDED, a
    REVISE's new revision): the ladder its compiled levels came from, since
    trade_ladder keeps only the latest row. ladder_snapshot is
    {"price_basis": "verdict_price" (the price compile_plan ran at, which on
    a SEEDED plan is not its entry_price), "ladder_computed_at", "atr_pct"
    (the ATR in percent of that price), "rung_count" (every rung in the
    row), "rungs": [{"offset_atr", "band_low_atr", "band_high_atr" (each
    (level - price) / ATR, 3 places), "types"}] in price order, for the rungs
    with a readable price, plus _price_basis_record's
    "quote_vs_ladder_close_pct" and "quote_session" (now: the verdict's
    time)}; no price or level is stored.
    ladder_snapshot_status: "ok", "no_ladder", "no_price", "no_atr" or
    "error:<class>" (snapshot None); error, when given, is the ladder
    read's failure (_with_levels), recorded as "error:<its class>". Never
    raises."""
    try:
        import config
        if not getattr(config, "PLAN_EDGE_RECORD_ENABLED", False):
            return {}
        if error is not None:
            return {"ladder_snapshot": None, "ladder_snapshot_status": f"error:{type(error).__name__}"}
        p = _num(price)
        if not ladder:
            return {"ladder_snapshot": None, "ladder_snapshot_status": "no_ladder"}
        if not p or p <= 0:
            return {"ladder_snapshot": None, "ladder_snapshot_status": "no_price"}
        a = _num(ladder.get("atr"))
        if not a or a <= 0:
            return {"ladder_snapshot": None, "ladder_snapshot_status": "no_atr"}

        def off(v):
            v = _num(v)
            return round((v - p) / a, 3) if v is not None else None
        rungs = sorted((r for r in (ladder.get("rungs") or []) if _num(r.get("price")) is not None),
                       key=lambda r: _num(r.get("price")))
        return {"ladder_snapshot": {
                    "price_basis": "verdict_price",
                    "ladder_computed_at": _iso(ladder.get("computed_at")),
                    "atr_pct": round(a / p * 100, 3),
                    "rung_count": len(ladder.get("rungs") or []),
                    "rungs": [{"offset_atr": off(r.get("price")), "band_low_atr": off(r.get("band_low")),
                               "band_high_atr": off(r.get("band_high")),
                               "types": list(r.get("types") or [])} for r in rungs],
                    **_price_basis_record(ladder, p, now)},
                "ladder_snapshot_status": "ok"}
    except Exception as e:
        return {"ladder_snapshot": None, "ladder_snapshot_status": f"error:{type(e).__name__}"}


def _add_trigger_now_record(ticker: str, parsed: dict, price, today: date, now=None) -> tuple:
    """Record only (config PLAN_EDGE_RECORD_ENABLED; off, {}), on an OPEN/ADD
    classified against an active plan, beside price_vs_add_trigger_pct (which
    uses the plan's stored add_trigger, compiled at the price of the verdict
    that wrote the plan): price_vs_add_trigger_now_pct, the same percent
    against the add_trigger compile_plan gives at this verdict's price and
    the current ladder, so a rung flip between the two shows. It is never
    >= 0: that add_trigger is the band_high of a rung at or above price +
    ATR, so the percent is the distance down to today's trigger at the
    verdict's own price, not a crossing, and it is not comparable to
    price_vs_add_trigger_pct as an event (what it should mean is Luke's).
    No level is stored. Beside it, _price_basis_record's
    quote_vs_ladder_close_pct (None until a ladder row is read) and
    quote_session (now: the verdict's time), on every status.
    add_trigger_now_status: "ok", "no_price",
    "no_ladder", "no_atr" (no, zero or unreadable ATR), "no_rung" (no rung
    at or above price + ATR), "no_band" (that rung has no band_high) or
    "error:<class>". One read (db.get_trade_ladder), which a REVISE's
    _with_levels then uses instead of its own, so a REVISE still reads the
    ladder once. Returns
    (record, ladder): the ladder read (a row, None, or the exception it
    raised), or _LADDER_UNREAD when nothing was read. Nothing reads the
    record; the relation is unchanged. Never raises."""
    ladder = _LADDER_UNREAD
    try:
        import config
        if not getattr(config, "PLAN_EDGE_RECORD_ENABLED", False):
            return {}, ladder
        out = {"price_vs_add_trigger_now_pct": None, "add_trigger_now_status": "no_price",
               **_price_basis_record(None, price, now)}
        p = _num(price)
        if not p or p <= 0:
            return out, ladder
        import db
        try:
            ladder = db.get_trade_ladder(ticker)
        except Exception as e:
            return {**out, "add_trigger_now_status": f"error:{type(e).__name__}"}, e
        if not ladder:
            return {**out, "add_trigger_now_status": "no_ladder"}, ladder
        out.update(_price_basis_record(ladder, p, now))
        a = _num(ladder.get("atr"))
        if not a or a <= 0:
            return {**out, "add_trigger_now_status": "no_atr"}, ladder
        lv = compile_plan(parsed or {}, p, ladder, None, today)
        trig = _num(lv.get("add_trigger"))
        if not trig or trig <= 0:
            why = "no_rung" if lv.get("t1") is None else "no_band"
            return {**out, "add_trigger_now_status": why}, ladder
        return {**out, "price_vs_add_trigger_now_pct": round((p - trig) / trig * 100, 2),
                "add_trigger_now_status": "ok"}, ladder
    except Exception as e:
        # The raw price, not p: p is unset when the failure came before it.
        return {"price_vs_add_trigger_now_pct": None,
                "add_trigger_now_status": f"error:{type(e).__name__}",
                **_price_basis_record(ladder if isinstance(ladder, dict) else None, price,
                                      now)}, ladder


def _with_levels(plan: dict, parsed: dict, price: float, ticker: str, today: date,
                 seen: dict | None = None, ladder=_LADDER_UNREAD, now=None) -> dict:
    """The plan to insert, with compile_plan's named levels (migration 82),
    each level's source and the ladder's computed_at (migration 84) added:
    record only, nothing reads them for trading. On any failure the
    plan is returned without them. seen, when given, gets the ladder's
    "atr" (None without a ladder row; unset when the read fails) and
    _ladder_snapshot_record's keys (record only; none when it is off; on a
    failure before they are set, the status is "error:<class>").
    ladder, when given, is this verdict's ladder read already made
    (_add_trigger_now_record): a row or None is used as the read, an
    exception is that read's failure. now (the verdict's time) is passed to
    the snapshot's price basis."""
    try:
        import db
        if ladder is _LADDER_UNREAD:
            ladder = db.get_trade_ladder(ticker)
        elif isinstance(ladder, Exception):
            raise ladder
        if seen is not None:
            seen["atr"] = (ladder or {}).get("atr")
            seen.update(_ladder_snapshot_record(ladder, price, now=now))
        lv = compile_plan(parsed, price, ladder, None, today)
        return {**plan, "structural_stop": lv.get("structural_stop"), "t1": lv.get("t1"),
                "t2": lv.get("t2"), "add_trigger": lv.get("add_trigger"),
                "levels_source": lv.get("source"), "level_sources": lv.get("level_sources"),
                "ladder_computed_at": (ladder or {}).get("computed_at")}
    except Exception as e:
        log.warning(f"[{ticker}] plan levels not compiled, plan stored without them: {e}")
        if seen is not None and "ladder_snapshot_status" not in seen:
            seen.update(_ladder_snapshot_record(None, price, error=e))   # never raises
        return plan


def _num(v) -> float | None:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if f == f and abs(f) < 1e6 else None


def _level_dispersion(ticker: str, parsed: dict) -> dict:
    """Log-only (audit 2026-11-08 19:19 #2): how far the model's own levels
    move across this ticker's verdicts over the last 24 h, this verdict
    included, in percent of price (no prices recorded). target_noise_frac
    is the relative bull-target move that the typical gap between two draws
    of expected_return_pct implies (target = price x (1 + r/100), so a gap
    of D pp moves it by about D / (100 + median r); D is the median absolute
    pairwise difference, not the range); revise_within_noise says whether
    that reaches the REVISE bar (_REVISE_LEVEL_PCT), i.e. whether a REVISE
    on this ticker-day could be sampling noise. Nothing reads it to decide.

    Per trigger (audit 2026-11-26 08:53 #3; revise_within_noise above is
    unchanged and stays the target's): invalidation_noise_frac is the same
    measure on expected_downside_pct (invalidation = price x (1 + d/100),
    so D / (100 + median d)); the plan's invalidation takes the
    downside_scenario dollar figure first, so this is the noise of the
    stated percent; invalidation_level_noise_frac is the same pairwise
    median on downside_scenario's dollar level as plan_from_verdict parses
    it (_dollars; draws without one left out; n_invalidation_level of them),
    over the median level, so the two can be compared (no level or price is
    recorded; the above-price check needs each draw's price, which isn't
    read, so it isn't applied). catalyst_date_flip_rate is the share of
    consecutive draws (time order) whose catalyst dates differ, and
    catalyst_date_pairwise_differ_frac the share of all draw pairs that
    differ, both on dates parsed as REVISE parses them (_catalyst_date;
    unparseable dates left out; None under two dates).
    revise_within_noise_by_trigger: "target" is revise_within_noise,
    "invalidation" whether invalidation_noise_frac reaches
    _REVISE_LEVEL_PCT, and "catalyst_date" always None: REVISE fires on
    any date change, so there is no level bar to compare a rate with, and
    a noise rule for dates is an analysis definition (Luke's). Never
    raises."""
    import statistics
    out = {"window_h": 24, "n": 0, "status": "ok"}
    try:
        import db
        rows = db.get_recent_verdict_levels(ticker, hours=24)
    except Exception as e:
        rows = []
        out["status"] = f"read_error:{type(e).__name__}"
    cur = {"expected_return_pct": parsed.get("expected_return_pct"),
           "expected_downside_pct": parsed.get("expected_downside_pct"),
           "catalyst_date": (parsed.get("catalyst") or {}).get("date"),
           "downside_scenario": (parsed.get("valuation") or {}).get("downside_scenario")}
    rows = [cur, *rows]
    rets = [x for x in (_num(r.get("expected_return_pct")) for r in rows) if x is not None]
    downs = [x for x in (_num(r.get("expected_downside_pct")) for r in rows) if x is not None]
    dates = {str(r.get("catalyst_date")).strip() for r in rows if r.get("catalyst_date")}
    out.update(n=len(rows), n_return=len(rets), catalyst_dates_distinct=len(dates))
    if len(rets) >= 2:
        med = statistics.median(rets)
        rng = max(rets) - min(rets)
        # The noise measure is the median absolute difference between two
        # draws: a REVISE compares one verdict with one plan, and the full
        # range grows with the number of draws (audit 2026-11-08 21:30 #4).
        pair = statistics.median(abs(a - b) for i, a in enumerate(rets) for b in rets[i + 1:])
        out.update(return_min=round(min(rets), 2), return_max=round(max(rets), 2),
                   return_range_pp=round(rng, 2), return_median=round(med, 2),
                   return_pairwise_median_pp=round(pair, 2))
        noise = pair / (100 + med) if (100 + med) > 0 else None
        out["target_noise_frac"] = round(noise, 4) if noise is not None else None
        out["revise_within_noise"] = (noise >= _REVISE_LEVEL_PCT) if noise is not None else None
    else:
        out.update(target_noise_frac=None, revise_within_noise=None)
    if len(downs) >= 2:
        out["downside_range_pp"] = round(max(downs) - min(downs), 2)
    try:   # its own guard: a surprise here must not cost the keys above
        out.update(_trigger_noise(downs, rows, out.get("revise_within_noise")))
    except Exception as e:
        out["trigger_noise_error"] = type(e).__name__
    return out


def _trigger_noise(downs: list, rows: list, target_within) -> dict:
    """_level_dispersion's per-trigger keys (see its docstring). rows are
    newest first (this verdict, then the read)."""
    import statistics
    inv = None
    if len(downs) >= 2:
        med = statistics.median(downs)
        pair = statistics.median(abs(a - b) for i, a in enumerate(downs) for b in downs[i + 1:])
        inv = round(pair / (100 + med), 4) if (100 + med) > 0 else None
    dates = [d for d in (_catalyst_date(r.get("catalyst_date")) for r in rows
                         if r.get("catalyst_date")) if d is not None]
    flip = differ = None
    if len(dates) >= 2:
        flip = round(sum(a != b for a, b in zip(dates, dates[1:])) / (len(dates) - 1), 4)
        pairs = [(a, b) for i, a in enumerate(dates) for b in dates[i + 1:]]
        differ = round(sum(a != b for a, b in pairs) / len(pairs), 4)
    levels = [x for x in (_dollars(r.get("downside_scenario")) for r in rows) if x is not None]
    lvl = None
    if len(levels) >= 2:
        med = statistics.median(levels)
        pair = statistics.median(abs(a - b) for i, a in enumerate(levels) for b in levels[i + 1:])
        lvl = round(pair / med, 4) if med > 0 else None
    return {"invalidation_noise_frac": inv, "invalidation_level_noise_frac": lvl,
            "n_invalidation_level": len(levels), "n_catalyst_date": len(dates),
            "catalyst_date_flip_rate": flip, "catalyst_date_pairwise_differ_frac": differ,
            "revise_within_noise_by_trigger": {
                "target": target_within,
                "invalidation": (inv >= _REVISE_LEVEL_PCT) if inv is not None else None,
                "catalyst_date": None}}


def observe(ticker: str, parsed: dict, action: str, conviction: int, brief: str,
            now=None, seen: dict | None = None) -> dict:
    """_observe plus level_dispersion on every result (log-only), and
    session_open (audit 2026-11-26 08:53 #1): whether now (the verdict's
    time; the clock when None) is inside an NYSE regular session
    (market_calendar.is_regular_session; None past the calendar), so plan
    rows written on a closed session, such as holiday REVISEs, can be
    filtered beside a REVISE's revise_from_unexecuted. At exactly the close
    session_open is False while the plan records' quote_session reads "rth"
    (_quote_session: each follows its source). seen, when given,
    gets "plan": the active plan the verdict was classified against (unset
    when none was), for agents/adverse_vs_plan.py. Never raises."""
    out = _observe(ticker, parsed, action, conviction, brief, now=now, seen=seen)
    try:
        out["level_dispersion"] = _level_dispersion(ticker, parsed or {})
    except Exception as e:
        out["level_dispersion"] = {"status": f"error:{type(e).__name__}"}
    try:
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        from market_calendar import is_regular_session
        at = (now or datetime.now(timezone.utc)).astimezone(ZoneInfo("America/New_York"))
        out["session_open"] = is_regular_session(at)
    except Exception:
        out["session_open"] = None
    return out


def _observe(ticker: str, parsed: dict, action: str, conviction: int, brief: str,
             now=None, seen: dict | None = None) -> dict:
    """Record one verdict against the ticker's plan. Never raises.

    now sets the trading date and bounds only the exit_sells read. The stop
    record, broker position, plan and closed-outcome reads are current
    state, so a call with a past now is not a point-in-time replay
    (professor m581; d4d8703's message says more than this)."""
    try:
        import config
        import db
        from datetime import datetime, timezone
        from zoneinfo import ZoneInfo
        now = now or datetime.now(timezone.utc)
        et = ZoneInfo("America/New_York")
        today = now.astimezone(et).date()   # trading dates are ET, not UTC
        price = brief_price(brief)
        # "held" is still "has a stop row": what FOLLOW/DIVERGE and
        # plan_live mean is a metric choice (Luke's). The broker's view is
        # recorded beside it, log-only, so a broker position with no stop row
        # (or a lingering row) shows up (audit A1031-0453-2).
        # Strict: a failed read is an ERROR row, not "not held", which would
        # close a held_seed plan as "position closed" (SEF 139g).
        stop = db.get_position_stop(ticker, strict=True)
        held = stop is not None
        try:
            import tasks
            broker, broker_reason, _ = tasks._broker_held(ticker)
        except Exception:
            broker, broker_reason = None, "error"
        held_info = {"held_broker": broker, "held_broker_reason": broker_reason,
                     "held_mismatch": broker is not None and broker != held}
        plan = db.get_active_plan(ticker)
        new = (plan_from_verdict(ticker, parsed, conviction, price, today)
               if price and action in ("OPEN", "ADD") else None)

        # Close a plan that ran past its horizon, or a plan whose position
        # is gone, before judging this verdict (professor M93).
        close_check = {"would_close_on_exit": None, "close_outcome_id": None,
                       "close_check_status": "not_checked", "stopped_out_since_plan": None}
        if plan is not None:
            reason = None
            if plan.get("horizon_end") and today > plan["horizon_end"]:
                reason = "expired"
            elif plan.get("source") == "held_seed" and not held:
                reason = "position closed"
            elif not held and plan.get("created_at"):
                # An OPEN/ADD plan whose position has since closed (stop,
                # EXIT, profit-take). A plan that never filled has no closed
                # trade after it, so it stays open. On a lookup error the
                # plan is kept. The check runs with PLAN_CLOSE_ON_EXIT off
                # too and is recorded (would_close_on_exit), so the switch's
                # effect can be measured without turning it on (professor
                # M315); only the switch closes the plan.
                try:
                    # A revision postdates its trade's entry, so the entry
                    # is bounded by the chain's first plan (M282).
                    entered = (db.plan_root_created_at(plan["id"]) if plan.get("revision")
                               else None) or plan["created_at"]
                    closed = db.outcome_closed_since(ticker, plan["created_at"], entered_since=entered)
                    # Log-only (audit 11-22 04:56 #1): the exit's time and
                    # kind beside the flag. Recorded only while the plan
                    # stays active (with PLAN_CLOSE_ON_EXIT on the plan
                    # closes and this record isn't written). kind is
                    # trade_outcomes.exit_source ("broker_exit": closed at
                    # the broker by an order the bot didn't place, such as a
                    # resting stop's fill), "unknown" when unset.
                    close_check = {"would_close_on_exit": bool(closed),
                                   "close_outcome_id": (closed or {}).get("id"),
                                   "close_check_status": "ok",
                                   "stopped_out_since_plan": (
                                       {"exit_at": _iso(closed.get("exit_at") or closed.get("exit_date")),
                                        "kind": closed.get("exit_source") or "unknown",
                                        "outcome_id": closed.get("id")} if closed else None)}
                    if closed and config.PLAN_CLOSE_ON_EXIT:
                        reason = "position closed"
                except Exception as e:
                    close_check["close_check_status"] = "error"
                    log.warning(f"[{ticker}] plan {plan['id']} closed-trade lookup failed: {e}")
            if reason:
                db.touch_plan(plan["id"], "CLOSED", close_reason=reason)
                if reason == "expired":
                    # The plan's time stop: this verdict is the decision at
                    # its horizon, though a held name re-seeds at once
                    # (audit A1031-0053-1b). Recorded only.
                    held_info.update(decision_at_horizon=True, expired_plan_id=plan["id"])
                plan = None

        if plan is None:
            if new:
                lv_seen: dict = {}   # not `seen`: that one is the caller's
                return {"relation": "NEW_PLAN",
                        "plan_id": db.insert_plan(_with_levels(new, parsed, price, ticker, today,
                                                               seen=lv_seen, now=now)),
                        "price": price,
                        "held": held, "plan_live": held, **held_info,
                        **_horizon_record(new, today), **_reseed_record(ticker, new, stop, held, now),
                        **_breach_context_record(ticker, price, stop, held, now),
                        **{k: lv_seen[k] for k in _LADDER_SNAPSHOT_KEYS if k in lv_seen}}
            if stop and price:
                seed = plan_from_verdict(ticker, parsed, conviction, price, today)
                seed.update(source="held_seed", entry_price=stop["entry_price"],
                            invalidation_price=stop["stop_price"],
                            bucket=stop.get("thesis_bucket") or seed["bucket"])
                # The stored row gets compile_plan's levels as NEW_PLAN's does
                # (audit 2026-11-26-1053 #3; record only): _with_levels keeps
                # every seed field, so invalidation_price stays the stop and
                # source held_seed. The record below reads the seed itself.
                lv_seen = {}
                # Record only (audit 2026-12-05-0723 #5, R50): the seed takes
                # the stop as its invalidation with no check, so it can be
                # born at or below it (NVDA plans 6 and 7 on 11-05) and close
                # as INVALIDATE on its next verdict. None without a usable stop.
                try:
                    born_breached = float(price) <= float(stop["stop_price"])
                except (TypeError, ValueError, KeyError):
                    born_breached = None
                return {"relation": "SEEDED",
                        "plan_id": db.insert_plan(_with_levels(seed, parsed, price, ticker, today,
                                                               seen=lv_seen, now=now)),
                        "price": price, "seed_born_breached": born_breached,
                        "held": held, "plan_live": True, **held_info,
                        **_horizon_record(seed, today), **_reseed_record(ticker, seed, stop, held, now),
                        **_breach_context_record(ticker, price, stop, held, now),
                        **{k: lv_seen[k] for k in _LADDER_SNAPSHOT_KEYS if k in lv_seen}}
            return {"relation": "NO_PLAN", "price": price, "held": held, **held_info}

        if seen is not None:
            seen["plan"] = plan   # the plan judged against (record only)
        out = classify(plan, action, new, price, today, held)
        out["price"] = price
        ladder_now = _LADDER_UNREAD
        if action in ("OPEN", "ADD"):   # beside classify's add record; never raises
            rec, ladder_now = _add_trigger_now_record(ticker, parsed, price, today, now=now)
            out.update(rec)
        # A plan written by an OPEN that never filled (sized to 0 shares) is
        # not a live plan: WATCH/HOLD on it reads as FOLLOW (audit A0100-4).
        # Count FOLLOW/DIVERGE on plan_live rows only.
        out.update(held=held, plan_source=plan.get("source"), plan_live=held, **held_info,
                   **close_check, **_breach_context_record(ticker, price, stop, held, now))
        out["plan_age_days"] = ((today - plan["created_at"].astimezone(et).date()).days
                                if plan.get("created_at") else None)
        # The plan's invalidation beside the stop record (audit 11-06 03:34
        # #1): the plan says "wrong below X", the recorded stop is Y. Under a
        # native trail the broker ratchets its own trigger and the record can
        # lag (execution._whole_position_stop), so trailing_active is kept
        # beside it (professor 59q). Log-only; which level governs is Luke's.
        out["invalidation_vs_stop"] = None
        if held:
            try:
                inv, sp = plan.get("invalidation_price"), (stop or {}).get("stop_price")
                inv = float(inv) if inv is not None else None
                sp = float(sp) if sp is not None else None
                out["invalidation_vs_stop"] = {
                    "invalidation": inv, "stop": sp,
                    "gap_frac": round(inv / sp - 1, 4) if inv and sp else None,
                    "stop_below_invalidation": (sp < inv) if inv and sp else None,
                    "trailing_active": (stop or {}).get("trailing_active")}
            except Exception:
                pass
        # With PLAN_CLOSE_ON_EXIT off (the default), an analyst plan stays
        # active after its position is sold, so a re-entry is judged against
        # the plan the exit ended (audit 11-05 21:30 #1). Record-only: whether
        # such a plan should close is a metric choice (packet G75).
        # exit_sells names the sales (count, last id, write time, reason) so
        # a TRIM can be told from the sale that closed the position; the
        # status says whether it was checked (professor m580).
        out.update(exited_since_plan=None, exit_sells=None, exited_since_plan_status="not_checked")
        if not held and plan.get("created_at"):
            try:
                # Unknown on a DB error, not "not sold" (professor m578).
                sells = db.sell_trades_since(ticker, plan["created_at"], now)
                out.update(exited_since_plan=sells is not None, exit_sells=sells,
                           exited_since_plan_status="ok")
            except Exception as e:
                out["exited_since_plan_status"] = "error"
                log.debug(f"[{ticker}] exited_since_plan failed: {e}")
        last = plan.get("last_seen_at") or plan.get("created_at")
        out["would_coalesce"] = bool(
            out["relation"] == "FOLLOW" and last
            and (now - last).total_seconds() < _COALESCE_HOURS * 3600)
        if held and price and out["relation"] not in ("REVISE", "INVALIDATE"):
            # Its own guard: malformed model fields must not skip the
            # touch_plan below (review of eed0fcb).
            try:
                out.update(_would_revise(plan, parsed, conviction, price, today, ticker))
            except Exception as e:
                log.debug(f"[{ticker}] would_revise failed: {e}")
                out["would_revise"] = None
            if action not in ("OPEN", "ADD") and out.get("would_revise") is True:
                # Record only: the amendment this verdict would make (never raises).
                out.update(_amendment_record(plan, parsed, conviction, price, today, ticker,
                                             action, out.get("would_revise_why")))
        if out["relation"] == "REVISE":
            new.update(revision=(plan.get("revision") or 0) + 1, replaces_id=plan["id"])
            db.touch_plan(plan["id"], "REVISE")
            seen: dict = {}
            out["new_plan_id"] = db.insert_plan(_with_levels(new, parsed, price, ticker, today, seen,
                                                             ladder=ladder_now, now=now))
            # Log-only (audit 2026-11-17 #4): whether the revision lowered the
            # line in the sand, and how close to it the buy came, from the
            # levels already here and the ladder read for the new revision.
            out.update(_invalidation_record(plan, new, price, seen.get("atr")))
            out.update(_horizon_record(new, today))
            out.update({k: seen[k] for k in _LADDER_SNAPSHOT_KEYS if k in seen})
            out.update(_revise_execution_record(ticker, plan, now))
        elif out["relation"] == "INVALIDATE":
            db.touch_plan(plan["id"], "INVALIDATE", close_reason="price at or below invalidation")
        else:
            db.touch_plan(plan["id"], out["relation"])
        return out
    except Exception as e:
        log.error(f"[{ticker}] plan shadow failed: {e}")   # error level so the log monitor sees it
        return {"relation": "ERROR", "error": str(e)[:200]}


_RUNG_EDGE_KEYS = ("rung_count", "t1_edge_margin_atr", "t1_edge_inside_atr",
                   "stop_edge_margin_atr", "stop_edge_inside_atr")


def _rung_edge_record(price, atr, rungs: list, have_ladder: bool) -> dict:
    """Record only, on compile_plan's output (config PLAN_EDGE_RECORD_ENABLED;
    the caller checks it): how far the price sits from the two 1-ATR edges
    that pick the t1 / add_trigger rung and the structural stop's rung
    (plan-identity-design.md: on a sparse ladder a rung near an edge moves
    t1 by a whole rung when the live price moves a fraction of an ATR). In
    ATRs, 3 places; each None without the ATR or without that rung.

      rung_count            the ladder's rungs (None without a ladder row)
      t1_edge_margin_atr    (t1 rung - (price + ATR)) / ATR: the rise that
                            takes the t1 rung out, so t1 moves up a rung
      t1_edge_inside_atr    ((price + ATR) - r) / ATR for the highest rung r
                            under that edge: the fall that makes r t1
      stop_edge_margin_atr  ((price - ATR) - support rung) / ATR: the fall
                            that moves the stop's rung down a rung
      stop_edge_inside_atr  (r - (price - ATR)) / ATR for the lowest rung r
                            above that edge: the rise that makes r the
                            stop's rung

    Uses compile_plan's own rule (>= price + ATR; <= price - ATR) on the same
    rungs and price; no read. Changes no level. Never raises."""
    out = {k: None for k in _RUNG_EDGE_KEYS}
    try:
        out["rung_count"] = len(rungs) if have_ladder else None
        p, a = _num(price), _num(atr)
        if not p or p <= 0 or not a or a <= 0:
            return out
        levels = sorted(x for x in (_num(r.get("price")) for r in rungs) if x is not None)
        up, down = p + a, p - a
        above = [x for x in levels if x >= up]
        under = [x for x in levels if x < up]
        sup = [x for x in levels if x <= down]
        over = [x for x in levels if x > down]
        out.update(
            t1_edge_margin_atr=round((above[0] - up) / a, 3) if above else None,
            t1_edge_inside_atr=round((up - under[-1]) / a, 3) if under else None,
            stop_edge_margin_atr=round((down - sup[-1]) / a, 3) if sup else None,
            stop_edge_inside_atr=round((over[0] - down) / a, 3) if over else None)
        return out
    except Exception as e:
        return {**out, "edge_record_error": type(e).__name__}


def compile_plan(parsed: dict, price: float, ladder: dict | None, actual_stop,
                 today: date) -> dict:
    """A concrete trade plan from the analyst's view plus the stock's price
    structure (trade_ladder rungs), shadow only (audit A2114-1): today the
    stop, targets and trailing come from generic rules and ignore both.

      structural_stop  below the nearest support rung (by 0.5 ATR) that sits
                       at least 1 ATR under price; the analyst's invalidation
                       when there is no ladder
      t1               the nearest resistance rung at least 1 ATR above price
      t2               the analyst's bull target, else the blended fair value
                       or the next resistance
      add_trigger      a close above t1's band (breakout through resistance)
      time_stop        the plan horizon (catalyst + grace, or bucket days)

    level_sources names where each of structural_stop, t1, t2 and add_trigger
    came from: "ladder_support", "analyst_invalidation", "ladder_resistance",
    "analyst_target", "fair_value", or "none" when the level is None.

    Logged next to the stop sizing actually places, so the gap between the
    plan and the trade can be measured before anything is wired in."""
    base = plan_from_verdict("", parsed, 0, price, today)
    out = {"source": "ladder" if ladder else "analyst_only",
           "invalidation_analyst": base["invalidation_price"], "time_stop": str(base["horizon_end"]),
           "catalyst_date": str(base["catalyst_date"]) if base["catalyst_date"] else None}
    atr = float((ladder or {}).get("atr") or 0) or None
    rungs = sorted((ladder or {}).get("rungs") or [], key=lambda r: r["price"])
    supports = [r for r in rungs if atr and r["price"] <= price - atr]
    resist = [r for r in rungs if atr and r["price"] >= price + atr]
    stop = round(supports[-1]["price"] - 0.5 * atr, 2) if supports else base["invalidation_price"]
    t1 = resist[0]["price"] if resist else None
    t2 = base["target_price"]
    t2_from = "analyst_target"
    if t2 is None:
        fv = (ladder or {}).get("fair_value_blended")
        fv = float(fv) if fv and float(fv) > price else None
        t2, t2_from = (fv, "fair_value") if fv else \
            (resist[1]["price"] if len(resist) > 1 else None, "ladder_resistance")
    out.update(
        structural_stop=stop, t1=t1, t2=round(t2, 2) if t2 else None,
        add_trigger=resist[0].get("band_high") if resist else None,
        support_types=supports[-1]["types"] if supports else None,
        resistance_types=resist[0]["types"] if resist else None,
        actual_stop=float(actual_stop) if actual_stop else None,
    )
    if stop and stop < price:
        out["structural_stop_pct"] = round((price - stop) / price * 100, 2)
        if t1:
            out["r_to_t1"] = round((t1 - price) / (price - stop), 2)
    if out["actual_stop"] and stop:
        out["stop_gap_pct"] = round((out["actual_stop"] - stop) / price * 100, 2)  # + = actual is tighter
    # Where each level came from ("none" when the level is None); "source"
    # above only says whether a ladder row existed.
    from_ = {"structural_stop": "ladder_support" if supports else "analyst_invalidation",
             "t1": "ladder_resistance", "t2": t2_from, "add_trigger": "ladder_resistance"}
    out["level_sources"] = {k: v if out[k] is not None else "none" for k, v in from_.items()}
    try:   # record only: a surprise here must not cost the levels above
        import config
        if getattr(config, "PLAN_EDGE_RECORD_ENABLED", False):
            out.update(_rung_edge_record(price, atr, rungs, ladder is not None))
    except Exception as e:
        out["edge_record_error"] = type(e).__name__
    return out


def level_hits(plan: dict, price: float | None, today: date) -> list[tuple[str, float | str]]:
    """Plan levels or dates the price or calendar has reached: what a level
    watcher would re-review on (audit A2114-4/-7). Pure; log-only caller."""
    hits = []
    if price is not None and plan.get("invalidation_price") and price <= plan["invalidation_price"]:
        hits.append(("invalidation", plan["invalidation_price"]))
    if price is not None and plan.get("target_price") and price >= plan["target_price"]:
        hits.append(("target", plan["target_price"]))
    if plan.get("horizon_end") and today > plan["horizon_end"]:
        hits.append(("horizon_end", str(plan["horizon_end"])))
    elif plan.get("catalyst_date") and today > plan["catalyst_date"]:
        hits.append(("catalyst_passed", str(plan["catalyst_date"])))
    return hits


# The compiled levels compile_plan stores on the plan (migration 82), with the
# side the price crosses them from. time_stop is the plan's horizon_end.
COMPILED_PRICE_LEVELS = (("structural_stop", "down"), ("t1", "up"), ("t2", "up"),
                         ("add_trigger", "up"))


def compiled_level_state(plan: dict, price: float | None, today: date) -> dict:
    """Record only (config PLAN_COMPILED_HIT_SHADOW_ENABLED): where the price
    and calendar stand against the plan's compiled levels, which level_hits
    does not watch. Per level: {"crossed": True/False, or None with no price
    or no level; "direction": "down" (structural_stop: price at or below it),
    "up" (t1, t2, add_trigger: at or above it) or "date" (time_stop: today
    after horizon_end); "pct_vs_level": (price / level - 1) x 100, None
    without both; "reason": None, "no_level" or "no_price"}. The price is the
    watcher's intraday snapshot price, not a close (add_trigger is compiled
    as a close above t1's band). Pure; nothing reads it for trading."""
    out = {}
    for name, direction in COMPILED_PRICE_LEVELS:
        level = plan.get(name)
        rec = {"crossed": None, "direction": direction, "pct_vs_level": None, "reason": None}
        if not isinstance(level, (int, float)) or isinstance(level, bool) or level <= 0:
            rec["reason"] = "no_level"
        elif not isinstance(price, (int, float)) or isinstance(price, bool) or price <= 0:
            rec["reason"] = "no_price"
        else:
            rec["crossed"] = bool(price <= level if direction == "down" else price >= level)
            rec["pct_vs_level"] = round((price / level - 1) * 100, 3)
        out[name] = rec
    end = plan.get("horizon_end")
    out["time_stop"] = {"crossed": bool(today > end) if isinstance(end, date) else None,
                        "direction": "date", "pct_vs_level": None,
                        "reason": None if isinstance(end, date) else "no_level",
                        "date": str(end) if isinstance(end, date) else None}
    return out
