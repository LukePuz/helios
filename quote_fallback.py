"""Yahoo 1-minute bars as a second quote source for a BUY whose IBKR quote is
stale. tasks.stale_quote_fallback_shadow logs what a fallback would have
said (price, drift against the sizing price, the opening-gap check on these
bars), so whether to use one, and the age bound N for its bar, can be
decided from data. live_fallback_check is the one live use: execution reads
it only when config STALE_QUOTE_FALLBACK_ENABLED is on (default off), with
N = STALE_QUOTE_FALLBACK_MAX_AGE_MIN; everything else here is record only.

Kept out of market_data on purpose: that module's whole source is hashed
into every verdict's brief_template_full_sha (agents/analyst._BRIEF_MODULES),
and this adds nothing to the brief.
"""
import logging
from datetime import datetime, time, timezone
from time import monotonic as _monotonic

log = logging.getLogger(__name__)

SOURCE = "yahoo_1m"
_RTH_OPEN, _RTH_CLOSE = time(9, 30), time(16, 0)
# execution.execute_approved's price-drift abort, a literal there: a BUY
# whose |price - price_at_sizing| / price_at_sizing is above this aborts.
DRIFT_ABORT_FRAC = 0.08


def _et():
    from zoneinfo import ZoneInfo
    return ZoneInfo("America/New_York")


def _in_rth(ts) -> bool:
    """A bar that STARTED 09:30-16:00 ET (an early close's last hours read
    as in RTH: known limit)."""
    return _RTH_OPEN <= ts.astimezone(_et()).time() < _RTH_CLOSE


def minute_bars(ticker: str):
    """Today's Yahoo 1-minute bars, pre- and post-market rows included."""
    import yfinance as yf
    return yf.Ticker(ticker).history(period="1d", interval="1m", prepost=True)


def last_minute_close(df, at=None) -> tuple[float | None, str | None]:
    """The last close in df whose bar started at or before `at` (all bars
    when None) and that bar's START time (ISO); (None, None) when none."""
    if df is not None and not df.empty and at is not None:
        df = df[df.index <= at]   # a bar that arrived after `at` doesn't count
    if df is None or df.empty:
        return None, None
    return float(df["Close"].iloc[-1]), df.index[-1].isoformat()


def get_fallback_quote(ticker: str, at=None, bars=None) -> dict:
    """The quote a Yahoo fallback would have used at `at` (now when None):
    {"price", "bar_at" (bar start, ISO), "age_min" (bar start to `at`),
    "in_rth" (see _in_rth), "source", "error"}. bars: a frame from
    minute_bars, so one fetch can serve the gap check too. No freshness rule
    is applied. Never raises."""
    out = {"price": None, "bar_at": None, "age_min": None, "in_rth": None,
           "source": SOURCE, "error": None}
    try:
        ref = at or datetime.now(timezone.utc)
        price, bar_at = last_minute_close(minute_bars(ticker) if bars is None else bars, ref)
        bar = datetime.fromisoformat(bar_at) if bar_at else None
        out.update(price=price, bar_at=bar_at,
                   age_min=round((ref - bar).total_seconds() / 60, 1) if bar else None,
                   in_rth=_in_rth(bar) if bar else None)
    except Exception as e:
        out["error"] = type(e).__name__
    return out


def drift_record(price, price_at_sizing) -> dict:
    """drift_pct (signed, percent) of price against the sizing price, and
    would_pass_drift under execution's abort (|drift| at most
    DRIFT_ABORT_FRAC passes); both None when either price is unknown.
    Never raises."""
    try:
        p, s = float(price), float(price_at_sizing)
        if not (p > 0 and s > 0):
            raise ValueError("non-positive price")
    except (TypeError, ValueError):
        return {"drift_pct": None, "would_pass_drift": None}
    frac = (p - s) / s
    return {"drift_pct": round(frac * 100, 4), "would_pass_drift": abs(frac) <= DRIFT_ABORT_FRAC}


def daily_bars(ticker: str):
    """Yahoo daily bars for the last 5 sessions (today's partial one too)."""
    import yfinance as yf
    return yf.Ticker(ticker).history(period="5d", interval="1d")


def fallback_gap(ticker: str, at=None, bars=None, daily=None, today=None) -> dict:
    """market_data.check_gap_confirmation's rule run on Yahoo bars instead of
    IBKR's: today's regular-hours 1-minute bars that started at or before
    `at`, and the prior close from the last Yahoo daily bar before today.
    Same thresholds, labels (no_gap, pending, confirmed, failed, unreadable)
    and fields as that function's dict: status, gap_pct, retracement_pct,
    prior_close, open_price, current_price (None when not computed), plus
    rth_bars: the number of today's regular-hours bars the rule read (None
    when not counted; "pending" means fewer than 10); "unreadable" also when
    Yahoo has no regular-hours bar yet. status is "error:<class>" instead of
    raising."""
    out = {"status": "unreadable", "gap_pct": None, "retracement_pct": None,
           "prior_close": None, "open_price": None, "current_price": None,
           "rth_bars": None}
    try:
        from config import GAP_CONFIRMATION_THRESHOLD_PCT, GAP_FAIL_RETRACEMENT_PCT
        ref = at or datetime.now(timezone.utc)
        today = today or ref.astimezone(_et()).date()
        df = minute_bars(ticker) if bars is None else bars
        if df is None or df.empty:
            return out
        rth = df[[ts <= ref and _in_rth(ts) and ts.astimezone(_et()).date() == today
                  for ts in df.index]]
        if rth.empty:
            return out
        out["rth_bars"] = len(rth)
        d = daily_bars(ticker) if daily is None else daily
        if d is None or d.empty:
            return out
        before = d[[ts.date() < today for ts in d.index]]
        if before.empty:
            return out
        prior_close = float(before["Close"].iloc[-1])
        if not prior_close:
            return out
        open_price = float(rth["Open"].iloc[0])
        current_price = float(rth["Close"].iloc[-1])
        gap_pct = (open_price - prior_close) / prior_close
        out.update(gap_pct=gap_pct, prior_close=prior_close, open_price=open_price,
                   current_price=current_price)
        if abs(gap_pct) < GAP_CONFIRMATION_THRESHOLD_PCT:
            out["status"] = "no_gap"
            return out
        gap_size = open_price - prior_close
        retracement = ((open_price - current_price) / gap_size) if gap_size else 0.0
        out["retracement_pct"] = retracement
        if retracement >= GAP_FAIL_RETRACEMENT_PCT:
            out["status"] = "failed"
        else:
            out["status"] = "pending" if len(rth) < 10 else "confirmed"
        return out
    except Exception as e:
        out["status"] = f"error:{type(e).__name__}"
        return out


def fallback_gap_status(ticker: str, at=None, bars=None, daily=None, today=None) -> str:
    """fallback_gap's status label only (the shadow record's yf_gap_status).
    Record only. Returns "error:<class>" instead of raising."""
    return fallback_gap(ticker, at, bars=bars, daily=daily, today=today)["status"]


# Yahoo gap labels execution's gap section can act on when IBKR's own check
# is unreadable (execution._gap_with_yahoo_fallback): no_gap and confirmed
# proceed, pending takes the gap re-check chain, failed the fading-gap abort.
# unreadable and error:<class> leave IBKR's "unreadable" in place.
LIVE_GAP_USABLE = ("no_gap", "confirmed", "pending", "failed")

# After a bounded fetch times out in this process, live_fallback_check skips
# Yahoo for this long (reason "cooldown") instead of stacking another
# abandoned thread: yfinance serialises its cookie/crumb fetch behind one
# lock with 30 s defaults, so a stuck fetch can hold up every later read in
# the process (limitations audit 2026-12-06 15:23 #4).
FETCH_TIMEOUT_COOLDOWN_S = 60.0
_fetch_timeout_at = None   # _monotonic() of this process's last fetch timeout


def _in_fetch_cooldown() -> bool:
    """True within FETCH_TIMEOUT_COOLDOWN_S of this process's last
    _fetch_bars_bounded timeout. Never raises."""
    try:
        at = _fetch_timeout_at
        return at is not None and (_monotonic() - at) < FETCH_TIMEOUT_COOLDOWN_S
    except Exception:
        return False


def _fetch_bars_bounded(ticker: str, timeout_s: float):
    """(minute_bars, daily_bars, error) fetched on a daemon thread that is
    waited on for at most timeout_s in all (yfinance has no timeout of its
    own and can hang). error is "timeout" when the wait ran out (the thread
    is left to finish on its own and its result is dropped), the exception's
    class when a fetch raised, "no_data" when a fetch returned None, else
    None. A timeout starts this process's fetch cooldown (_in_fetch_cooldown).
    Never raises."""
    global _fetch_timeout_at
    import threading
    box = {}

    def _run():
        try:
            box["bars"] = minute_bars(ticker)
            box["daily"] = daily_bars(ticker)
        except Exception as e:
            box["error"] = type(e).__name__

    try:
        t = threading.Thread(target=_run, name=f"yf-fallback-{ticker}", daemon=True)
        t.start()
        t.join(timeout_s)
        if t.is_alive():
            _fetch_timeout_at = _monotonic()
            log.warning(f"[{ticker}] Yahoo fallback fetch still running after {timeout_s:g} s; "
                        f"thread {t.name} left to finish, result dropped")
            return None, None, "timeout"
    except Exception as e:
        return None, None, type(e).__name__
    if box.get("error"):
        return None, None, box["error"]
    if box.get("bars") is None or box.get("daily") is None:
        # None would make get_fallback_quote / fallback_gap_status fetch
        # again, unbounded: never passed on.
        return None, None, "no_data"
    return box["bars"], box["daily"], None


def warm_fetch(ticker: str = "SPY", timeout_s: float = 8.0) -> str:
    """One bounded Yahoo read (_fetch_bars_bounded) so this process has
    yfinance's cookie and crumb before the open (tasks.warm_yahoo_fallback).
    Returns "ok", "cooldown" (a fetch timed out here within
    FETCH_TIMEOUT_COOLDOWN_S; nothing read) or the fetch's error label. The
    bars are dropped. Never raises."""
    try:
        if _in_fetch_cooldown():
            return "cooldown"
        _bars, _daily, err = _fetch_bars_bounded(ticker, timeout_s)
        return err or "ok"
    except Exception as e:
        return f"error:{type(e).__name__}"


def live_fallback_check(ticker: str, price_at_sizing, max_age_min, timeout_s: float = 8.0,
                        at=None) -> dict:
    """The one Yahoo read execution makes for a BUY whose IBKR quote is stale
    or missing (config STALE_QUOTE_FALLBACK_ENABLED). Returns the record:
    {"accepted", "reason", "price", "bar_at", "age_min", "in_rth", "source",
    "drift_pct", "would_pass_drift", "gap_status", "max_age_min", "error"}.
    accepted means the Yahoo price can stand in for the stale IBKR quote:
    price > 0, the bar started in RTH, age_min <= max_age_min and a known
    sizing price > 0. The drift and the opening gap are recorded ("gap" is
    fallback_gap's dict) but are not acceptance rules: execute_approved's
    own drift abort and gap section judge them on this price, as they would
    a fresh IBKR quote. reason names the first rule that failed ("ok" when
    accepted). The fetch is bounded by timeout_s (_fetch_bars_bounded);
    within FETCH_TIMEOUT_COOLDOWN_S of a fetch timeout in this process no
    fetch is made and reason is "cooldown". Never raises."""
    rec = {"accepted": False, "reason": None, "price": None, "bar_at": None, "age_min": None,
           "in_rth": None, "source": SOURCE, "drift_pct": None, "would_pass_drift": None,
           "gap_status": None, "gap": None, "max_age_min": max_age_min, "error": None}
    try:
        if _in_fetch_cooldown():
            rec["reason"] = "cooldown"
            return rec
        bars, daily, err = _fetch_bars_bounded(ticker, timeout_s)
        if err:
            rec.update(error=err, reason="timeout" if err == "timeout" else "fetch_error")
            return rec
        ref = at or datetime.now(timezone.utc)
        q = get_fallback_quote(ticker, ref, bars=bars)
        rec.update(price=q.get("price"), bar_at=q.get("bar_at"), age_min=q.get("age_min"),
                   in_rth=q.get("in_rth"), error=q.get("error"))
        rec.update(drift_record(rec["price"], price_at_sizing))
        rec["gap"] = fallback_gap(ticker, ref, bars=bars, daily=daily)
        rec["gap_status"] = rec["gap"]["status"]
        price, age = rec["price"], rec["age_min"]
        sized = price_at_sizing
        if q.get("error"):
            rec["reason"] = "quote_error"
        elif not (isinstance(price, (int, float)) and price > 0):
            rec["reason"] = "no_price"
        elif rec["in_rth"] is not True:
            rec["reason"] = "bar_not_rth"
        elif age is None or max_age_min is None or float(age) > float(max_age_min):
            rec["reason"] = "too_old"
        elif isinstance(sized, bool) or not (isinstance(sized, (int, float)) and sized > 0):
            rec["reason"] = "no_sizing_price"
        else:
            rec.update(accepted=True, reason="ok")
    except Exception as e:
        rec.update(accepted=False, reason="error", error=type(e).__name__)
    return rec
