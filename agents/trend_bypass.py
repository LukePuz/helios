"""Trend-rule bypass: a buy a trend rule would stop may go on when the
company's reported numbers and analysts' estimates have not got worse
(requested 2026-12-25: a price fall caused by something other than sales,
such as a leadership scandal, should not stop a buy by itself).

Two rules ask it:
  entry_gate      crew._entry_gate's trend half (close below the 50- and
                  200-day averages while the market is below its 200-day)
  trend_template  analyst.analyze's 8-point uptrend check on Accelerator buys

Every check below must pass. The reads are the bot's own stored nightly data,
so a decision can be replayed from the database. A failed, missing or old
read fails its check, which leaves the trend rule in force.

  conviction      the verdict's conviction >= TREND_BYPASS_MIN_CONVICTION
  sales_growth    last reported year-over-year sales growth >=
                  TREND_BYPASS_MIN_SALES_GROWTH
  last_quarter    the last reported quarter's EPS met or beat the estimate
  sales_estimate  the consensus sales estimate is not cut by more than
                  TREND_BYPASS_MAX_ESTIMATE_CUT_PCT for any quarter covered
                  both now and about TREND_BYPASS_ESTIMATE_LOOKBACK_DAYS days
                  earlier
  eps_estimate    the same for the consensus EPS estimate
  fundamentals    the name has a stored market cap (the analyst caps
                  conviction at 6 without one, after the 8-point check)
  no_red_flag     no stored headline in the last TREND_BYPASS_RED_FLAG_DAYS
                  days matches agents/red_flag.py (late filing, restatement,
                  internal controls, auditor change); it fails when the name
                  has no stored headline in that time or the newest one stored
                  for any name is over a day old
  no_recent_buy   no approved buy of the name in TREND_BYPASS_REBUY_DAYS days

What this does not see: anything no estimate or red-flag headline shows yet.
Analysts can be late, and a scandal can hurt sales later.

config.TREND_BYPASS_MODE: "off" no read and no record; "shadow" the record
with what it would have done, nothing changes; "enforce" the buy goes on.
Every other gate, the sizing, the caps and the stops still apply.
"""
from __future__ import annotations

import logging
import math
from datetime import datetime, timedelta, timezone

log = logging.getLogger(__name__)

VERSION = 1
STAGE = "trend_bypass"
RULES = ("entry_gate", "trend_template")
MODES = ("off", "shadow", "enforce")
# An estimate baseline younger than this says too little about a cut.
MIN_BASELINE_AGE_DAYS = 14
# One older than this (a gap in the record) could hide a recent cut behind an
# earlier rise.
MAX_BASELINE_AGE_DAYS = 45
MAX_NEWS_AGE_DAYS = 1


def mode() -> str:
    """config.TREND_BYPASS_MODE; any other value reads as "shadow", which
    never lets a buy through."""
    try:
        import config
        m = getattr(config, "TREND_BYPASS_MODE", "off")
    except Exception:
        return "off"
    return m if m in MODES else "shadow"


def _num(v):
    if isinstance(v, bool) or v is None:
        return None
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _by_quarter(estimate) -> dict:
    """{quarter end date: consensus average} of one stored estimate dict."""
    out = {}
    for row in (estimate or {}).values() if isinstance(estimate, dict) else ():
        if isinstance(row, dict) and row.get("end_date"):
            avg = _num(row.get("avg"))
            if avg is not None:
                out[str(row["end_date"])] = avg
    return out


def estimate_change(now, then) -> dict | None:
    """Of the quarters both estimates cover, the one cut the most, with its
    change in percent of the earlier value's size. None when no quarter is in
    both, or an earlier value is 0."""
    a, b = _by_quarter(now), _by_quarter(then)
    common = sorted(set(a) & set(b))
    if not common or not all(b[q] for q in common):
        return None
    change, q = min((100 * (a[q] - b[q]) / abs(b[q]), q) for q in common)
    return {"quarter": q, "change_pct": round(change, 2), "quarters": len(common)}


def last_surprise(eps_history) -> float | None:
    """The newest reported quarter's EPS surprise as a fraction, or None."""
    rows = [r for r in (eps_history or []) if isinstance(r, dict) and r.get("quarter")]
    if not rows:
        return None
    return _num(max(rows, key=lambda r: str(r["quarter"])).get("surprisePercent"))


def _age_days(ts, now) -> float | None:
    if not isinstance(ts, datetime):
        return None
    ts = ts if ts.tzinfo else ts.replace(tzinfo=timezone.utc)
    return round((now - ts).total_seconds() / 86400, 4)


def decide(inputs: dict, conviction, now: datetime, cfg: dict) -> dict:
    """Pure: {"allowed", "failed", "checks"} from what db.get_trend_bypass_inputs
    returned. A check whose input is missing or old fails."""
    checks = {}

    def check(name, ok, **detail):
        checks[name] = {"ok": bool(ok), **detail}

    c = _num(conviction)
    check("conviction", c is not None and c >= cfg["min_conviction"], value=c, need=cfg["min_conviction"])

    fund = inputs.get("fundamentals") or {}
    f_age = _age_days(fund.get("recorded_at"), now)
    f_fresh = f_age is not None and 0 <= f_age <= cfg["max_data_age_days"]
    growth = _num(fund.get("revenue_growth_yoy"))
    check("sales_growth", f_fresh and growth is not None and growth >= cfg["min_sales_growth"],
          value=growth, need=cfg["min_sales_growth"], data_age_days=f_age)

    cap = _num(fund.get("market_cap"))
    check("fundamentals", cap is not None and cap > 0, value=cap is not None, need=True)

    cons, base = inputs.get("consensus") or {}, inputs.get("consensus_base") or {}
    c_age, b_age = _age_days(cons.get("fetched_at"), now), _age_days(base.get("fetched_at"), now)
    c_fresh = c_age is not None and 0 <= c_age <= cfg["max_data_age_days"]
    surprise = last_surprise(cons.get("eps_history"))
    check("last_quarter", c_fresh and surprise is not None and surprise >= 0,
          value=surprise, need=0, data_age_days=c_age)
    for name, key in (("sales_estimate", "revenue_estimate"), ("eps_estimate", "eps_estimate")):
        ch = estimate_change(cons.get(key), base.get(key))
        ok = (c_fresh and b_age is not None and ch is not None
              and MIN_BASELINE_AGE_DAYS <= b_age <= MAX_BASELINE_AGE_DAYS
              and ch["change_pct"] >= -cfg["max_estimate_cut_pct"])
        check(name, ok, value=ch and ch["change_pct"], need=-cfg["max_estimate_cut_pct"],
              quarter=ch and ch["quarter"], data_age_days=c_age, base_age_days=b_age)

    titles, n_age = inputs.get("titles"), _age_days(inputs.get("news_newest_at"), now)
    if not titles or n_age is None or n_age > MAX_NEWS_AGE_DAYS:
        check("no_red_flag", False, value="unread", need=[], titles_read=len(titles or []),
              news_age_days=n_age)
    else:
        from agents.red_flag import classes
        hits = sorted({cls for t in titles for cls in classes(t)})
        check("no_red_flag", not hits, value=hits, need=[], titles_read=len(titles), news_age_days=n_age)

    recent = inputs.get("recent_buy", "unread")
    check("no_recent_buy", recent is False, value=recent, need=False)

    failed = [n for n, r in checks.items() if not r["ok"]]
    return {"allowed": not failed, "failed": failed, "checks": checks}


def _cfg() -> dict:
    import config
    return {"min_conviction": config.TREND_BYPASS_MIN_CONVICTION,
            "min_sales_growth": config.TREND_BYPASS_MIN_SALES_GROWTH,
            "max_estimate_cut_pct": config.TREND_BYPASS_MAX_ESTIMATE_CUT_PCT,
            "lookback_days": config.TREND_BYPASS_ESTIMATE_LOOKBACK_DAYS,
            "red_flag_days": config.TREND_BYPASS_RED_FLAG_DAYS,
            "rebuy_days": config.TREND_BYPASS_REBUY_DAYS,
            "max_data_age_days": config.TREND_BYPASS_MAX_DATA_AGE_DAYS}


def evaluate(ticker: str, conviction, rule: str, now: datetime | None = None) -> dict | None:
    """The bypass record for one buy that `rule` would stop, or None when the
    mode is "off". record["applied"] is True only in "enforce" with every
    check passed: the caller then lets the buy past that one trend rule. A
    read or logic error returns a record with applied False. Never raises."""
    m = mode()
    if m == "off":
        return None
    rec = {"version": VERSION, "rule": rule, "mode": m, "allowed": False, "applied": False}
    try:
        now = now or datetime.now(timezone.utc)
        cfg = _cfg()
        import db
        inputs = db.get_trend_bypass_inputs(
            ticker, base_before=now - timedelta(days=cfg["lookback_days"]),
            titles_since=now - timedelta(days=cfg["red_flag_days"]))
        inputs["recent_buy"] = db.get_last_executed_approval(
            ticker, int(cfg["rebuy_days"] * 24), strict=True) is not None
        rec.update(decide(inputs, conviction, now, cfg))
        rec["applied"] = bool(m == "enforce" and rec["allowed"])
    except Exception as e:
        log.warning(f"[{ticker}] trend bypass not evaluated ({type(e).__name__}); the trend rule stands")
        rec.update({"allowed": False, "applied": False, "error": type(e).__name__})
    return rec


def summary(rec: dict | None) -> str:
    """One line for the log and the activity row."""
    if not rec:
        return "trend bypass off"
    if rec.get("error"):
        return f"trend bypass not evaluated ({rec['error']})"
    if rec.get("applied"):
        return "trend bypass applied: sales, last quarter and estimates held up, no red flag"
    if rec.get("allowed"):
        return "trend bypass would have let this through (shadow)"
    return "trend bypass not met: " + ", ".join(rec.get("failed") or [])


def log_row(ticker: str, action, conviction, rec: dict | None) -> None:
    """One activity_feed row (stage trend_bypass) per evaluation. Record
    only; queued, never raises."""
    if not rec:
        return
    try:
        import db
        db.log_activity_queued(STAGE, ticker, f"{action} c{conviction} [{rec['rule']}]: {summary(rec)}",
                               "neutral", {**rec, "action": action, "conviction": conviction,
                                           "env": db.TRADING_ENV})
    except Exception as e:
        log.warning(f"[{ticker}] trend bypass row not written: {type(e).__name__}")
