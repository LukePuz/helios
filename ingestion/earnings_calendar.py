"""
Earnings calendar ingestion via yfinance (free, no API key required).

Fetches next earnings dates for all watchlist tickers and caches them in the
earnings_calendar DB table. The scanner reads from DB (fast) rather than
calling yfinance on every scan.

Refresh every weekday at 8 AM ET via Celery beat.
"""
import logging
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

load_dotenv(dotenv_path=Path(__file__).parent.parent / ".env")

log = logging.getLogger(__name__)

# The exception class name of get_next_earnings_detail's last failed read,
# per ticker (record only): refresh_all_earnings pops it around each call to
# tell a failed read from "no future date"; the return value is unchanged.
_LAST_DETAIL_ERROR: dict[str, str] = {}


class _NoFundamentals404AsWarning(logging.Filter):
    """yfinance logs Yahoo's 404 "No fundamentals data found for symbol: X"
    at ERROR (its 'yfinance' logger, quote._fetch) when .calendar is read for
    a symbol without fundamentals, an ETF such as DRAM or QTUM, every
    morning. Added only around get_next_earnings_detail's .calendar read and
    only for that ticker: this lowers that one record to WARNING. The read,
    its None result and the fallback are unchanged; other errors, codes and
    tickers stay at ERROR."""
    def __init__(self, ticker: str):
        super().__init__()
        self.marker = f"No fundamentals data found for symbol: {ticker}\""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno == logging.ERROR:
            msg = record.getMessage()
            if "HTTP Error 404" in msg and self.marker in msg:
                record.levelno, record.levelname = logging.WARNING, "WARNING"
        return True


def get_next_earnings(ticker: str) -> date | None:
    """
    Fetch the next upcoming earnings date for a single ticker via yfinance.
    Returns None if unavailable or no upcoming date found.
    """
    return get_next_earnings_detail(ticker)[0]


def get_next_earnings_detail(ticker: str) -> tuple[date | None, bool]:
    """(next date, is_estimate). yfinance gives two dates for an estimated
    window and one for a set date; the window's start is used, flagged as an
    estimate rather than stored as confirmed (A1453-2)."""
    try:
        import yfinance as yf
        yf_log = logging.getLogger("yfinance")
        demote = _NoFundamentals404AsWarning(ticker)
        yf_log.addFilter(demote)
        try:
            info = yf.Ticker(ticker).calendar
        finally:
            yf_log.removeFilter(demote)
        if info is None:
            return None, False
        # yfinance returns a dict with "Earnings Date" key containing a list of timestamps
        earnings_dates = info.get("Earnings Date", [])
        if not earnings_dates:
            return None, False
        # Filter to future dates only, return the nearest
        today = date.today()
        future = [d.date() if hasattr(d, "date") else d for d in earnings_dates if (d.date() if hasattr(d, "date") else d) >= today]
        return (min(future), len(earnings_dates) > 1) if future else (None, False)
    except Exception as e:
        log.debug(f"[{ticker}] get_next_earnings failed: {e}")
        _LAST_DETAIL_ERROR[ticker] = type(e).__name__
        return None, False


def refresh_all_earnings() -> int:
    """
    Refresh earnings dates for all 75 watchlist tickers.
    Writes results to the earnings_calendar DB table.
    Returns count of tickers updated.
    """
    import db
    from knowledge_loader import get_all_tickers

    tickers = get_all_tickers()
    count = 0
    no_date = []
    checks: dict[str, dict] = {}   # record only (_record_earnings_checks)
    window = _catalyst_supersede_window()
    for ticker in tickers:
        chk = checks.setdefault(ticker, {"result": None, "next_date": None,
                                         "is_estimate": None, "error": None, "error_at": None,
                                         "catalyst_write": None, "catalyst_write_error": None,
                                         "catalyst_superseded": None})
        try:
            _LAST_DETAIL_ERROR.pop(ticker, None)
            d, is_estimate = get_next_earnings_detail(ticker)
            read_error = _LAST_DETAIL_ERROR.pop(ticker, None)
            if d:
                chk.update(result="future_date", next_date=d.isoformat(),
                           is_estimate=bool(is_estimate))
            elif read_error:
                chk.update(result="error", error=read_error, error_at="read")
            else:
                chk.update(result="no_future_date")
            if not d:
                no_date.append(ticker)
            if d:
                db.upsert_earnings_date(ticker, d, confirmed=not is_estimate, replace_future=True)
                try:
                    from catalyst_service.storage import upsert_earnings_from_sources
                    from knowledge_loader import get_watchlist_entry

                    entry = get_watchlist_entry(ticker) or {}
                    tier = entry.get("tier")
                    role = entry.get("role")
                    bucket_relevance = "tail" if tier == "Speculative" or role == "Moonshot" else "core"
                    sup = {} if window is not None else None
                    event_id = upsert_earnings_from_sources(
                        ticker=ticker,
                        aggregator_dates=[d],
                        sources=[
                            {
                                "name": "yfinance",
                                "url": f"https://finance.yahoo.com/quote/{ticker}",
                                "retrieved_at": datetime.now(timezone.utc).isoformat(),
                                "reported_date": d.isoformat(),
                            }
                        ],
                        bucket_relevance=bucket_relevance,
                        supersede_window_days=window,
                        superseded=sup,
                    )
                    chk["catalyst_write"] = "ok" if event_id else "no_event"
                    if sup:
                        chk["catalyst_superseded"] = sup
                except Exception as e:
                    chk.update(catalyst_write="error", catalyst_write_error=type(e).__name__)
                    log.warning(f"[{ticker}] catalyst calendar write failed: {e}")
                count += 1
                log.debug(f"[{ticker}] Next earnings: {d}")
        except Exception as e:
            log.warning(f"[{ticker}] refresh failed: {e}")
            chk.update(result="error", error=type(e).__name__,
                       error_at="write" if chk.get("result") == "future_date" else "read")
        time.sleep(0.25)  # yfinance rate limit

    log.info(f"Earnings calendar refreshed: {count}/{len(tickers)} tickers updated"
             + (f"; no upcoming date for {', '.join(no_date)}" if no_date else ""))
    dups = _warn_catalyst_duplicates()
    _record_earnings_checks(checks, catalyst_duplicates=dups, supersede_window=window)
    return count


def _catalyst_supersede_window() -> int | None:
    """config.CATALYST_SUPERSEDE_WINDOW_DAYS when
    CATALYST_SUPERSEDE_MOVED_ESTIMATES is on, else None (rows written as
    before). None when config can't be read."""
    try:
        import config
        if not getattr(config, "CATALYST_SUPERSEDE_MOVED_ESTIMATES", False):
            return None
        return int(getattr(config, "CATALYST_SUPERSEDE_WINDOW_DAYS", 30))
    except Exception:
        return None


def _earnings_check_context(tickers: list[str], today: date) -> dict:
    """One read-only read for the check record: the held tickers (the latest
    portfolio snapshot's positions, as tasks._held_tickers reads them, with
    the snapshot's age), and per ticker the last print (the latest
    earnings_date on or before today in earnings_calendar or
    earnings_calendar_history) and whether earnings_calendar has a row after
    today. For the cadence estimate: every earnings_calendar_history row
    ("history": {t: [(earnings_date, recorded_at)]}, oldest first) and
    earnings_calendar's dates on or before today ("calendar_past": {t:
    [date]}). {"held": set | None, "snapshot_age_min", "last_print": {t:
    date}, "has_future": {t: bool}, "history", "calendar_past", "error": None
    | class name}. Never raises."""
    out = {"held": None, "snapshot_age_min": None, "last_print": {}, "has_future": {},
           "history": {}, "calendar_past": {}, "error": None}
    try:
        import db
        from config import TRADING_ENV
        conn = db._get_conn()
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT positions_json, timestamp FROM portfolio_snapshots "
                            "WHERE trading_env=%s ORDER BY timestamp DESC LIMIT 1", (TRADING_ENV,))
                row = cur.fetchone()
                if row and row[0] is not None and row[1]:
                    ts = row[1] if row[1].tzinfo else row[1].replace(tzinfo=timezone.utc)
                    out["held"] = {str(t).upper() for t in (row[0] or {})}
                    out["snapshot_age_min"] = round(
                        (datetime.now(timezone.utc) - ts).total_seconds() / 60, 1)
                cur.execute(
                    "SELECT ticker, max(earnings_date) FROM ("
                    " SELECT ticker, earnings_date FROM earnings_calendar"
                    " UNION ALL SELECT ticker, earnings_date FROM earnings_calendar_history"
                    ") e WHERE ticker = ANY(%s) AND earnings_date <= %s GROUP BY ticker",
                    (list(tickers), today))
                out["last_print"] = {t: d for t, d in cur.fetchall()}
                cur.execute("SELECT DISTINCT ticker FROM earnings_calendar "
                            "WHERE ticker = ANY(%s) AND earnings_date > %s", (list(tickers), today))
                fut = {t for (t,) in cur.fetchall()}
                out["has_future"] = {t: t in fut for t in tickers}
                cur.execute("SELECT ticker, earnings_date, recorded_at FROM earnings_calendar_history "
                            "WHERE ticker = ANY(%s) ORDER BY ticker, recorded_at, id",
                            (list(tickers),))
                for t, d, at in cur.fetchall():
                    out["history"].setdefault(t, []).append((d, at))
                cur.execute("SELECT DISTINCT ticker, earnings_date FROM earnings_calendar "
                            "WHERE ticker = ANY(%s) AND earnings_date <= %s ORDER BY 1, 2",
                            (list(tickers), today))
                for t, d in cur.fetchall():
                    out["calendar_past"].setdefault(t, []).append(d)
            conn.rollback()
        finally:
            db._put_conn(conn)
    except Exception as e:
        out["error"] = type(e).__name__
    return out


def _cadence_prints(history: list, today: date) -> list[date]:
    """The past prints in earnings_calendar_history rows [(earnings_date,
    recorded_at)]: a date on or before today counts only when it was still
    the latest date the refresh had recorded on or before that day (ET), so
    an estimate that moved before it came is not a print. Sorted. Never
    raises."""
    try:
        from zoneinfo import ZoneInfo
        et = ZoneInfo("America/New_York")
        rows = sorted(((d, at if at.tzinfo else at.replace(tzinfo=timezone.utc))
                       for d, at in history if d and at), key=lambda r: r[1])
        out = []
        for d in sorted({d for d, _ in rows if d <= today}):
            seen = [r for r in rows if r[1].astimezone(et).date() <= d]
            if seen and seen[-1][0] == d:
                out.append(d)
        return out
    except Exception:
        return []


def _cadence_estimate(prints: list, collapse_days: int | None = None) -> dict:
    """est_next_print_from_cadence (source "cadence_estimate", flagged as an
    estimate): the last print plus the median gap between consecutive prints
    (days, rounded). prints: every print found, any order, repeats allowed.
    collapse_days: prints closer than this are one print, the later one
    kept (cadence_collapsed counts them); None keeps all. Recorded so any
    other rule can be recomputed: cadence_raw_prints (all distinct prints),
    cadence_prints (after collapsing), cadence_gaps_days, cadence_median_days.
    With fewer than two prints left the estimate is None and
    cadence_none_reason says why. Never raises."""
    out = {"cadence_source": "cadence_estimate", "cadence_raw_prints": [],
           "cadence_prints": [], "cadence_collapsed": 0, "cadence_gaps_days": [],
           "cadence_median_days": None, "est_next_print_from_cadence": None,
           "est_next_print_is_estimate": True, "cadence_none_reason": None}
    try:
        import statistics
        raw = sorted(set(prints))
        kept = []
        for d in raw:
            if kept and collapse_days and (d - kept[-1]).days < collapse_days:
                kept[-1] = d
                out["cadence_collapsed"] += 1
            else:
                kept.append(d)
        gaps = [(b - a).days for a, b in zip(kept, kept[1:])]
        out.update(cadence_raw_prints=[d.isoformat() for d in raw],
                   cadence_prints=[d.isoformat() for d in kept], cadence_gaps_days=gaps)
        if not raw:
            out["cadence_none_reason"] = "no_prints"
        elif len(kept) < 2:
            out["cadence_none_reason"] = ("one_print_after_collapse" if len(raw) > 1
                                          else "one_print")
        else:
            med = statistics.median(gaps)
            out.update(cadence_median_days=med,
                       est_next_print_from_cadence=(kept[-1] + timedelta(days=round(med))).isoformat())
    except Exception as e:
        out["cadence_none_reason"] = f"error:{type(e).__name__}"
    return out


def _record_earnings_checks(checks: dict, today: date | None = None,
                            catalyst_duplicates: list | None = None,
                            supersede_window: int | None = None) -> dict | None:
    """Record only (config.EARNINGS_CHECK_RECORD_ENABLED; roadmap 04fc): one
    activity row (stage earnings_calendar_check) per refresh saying, per
    ticker, that it was checked and what came back: result future_date /
    no_future_date (yfinance answered with no date on or after today) /
    error (the read raised, error_at "read"; or the date's write raised,
    "write"), the date and estimate flag when found, the error class. Plus,
    from _earnings_check_context: whether earnings_calendar has any future
    row after the refresh, the last print (the cadence's last kept print,
    below; last_print_max_any is the plain latest date on or before today in
    either table), days since it, and whether the name is held. A held name with no future row whose last print is
    config.EARNINGS_HELD_NO_DATE_WARN_DAYS or more days ago gets one WARNING
    line per refresh. Also per ticker (audit 2026-11-25-2256): catalyst_write
    (ok / no_event / error, with catalyst_write_error; None when no write was
    tried), since that write can fail while the result says future_date; and
    the cadence estimate (_cadence_estimate on _cadence_prints of the history
    and/or earnings_calendar's past dates, config.EARNINGS_CADENCE_*). Nothing
    reads the row; the table, the briefs and routing are unchanged. Also
    (roadmap 04fm): per ticker catalyst_superseded ({"superseded": [the
    dates this write superseded], "restored": the written row was itself
    superseded before, or "error"}; None when the switch is off or no write
    ran), and on the row catalyst_supersede_window_days (None when off),
    catalyst_superseded_n (dates superseded this refresh), and
    catalyst_future_duplicates / _n: the tickers that still have two or more
    future un-superseded earnings rows after the refresh
    (_warn_catalyst_duplicates; both None when that read failed). Returns
    the row's extra (None when off or on failure). Never raises."""
    try:
        import config
        if not getattr(config, "EARNINGS_CHECK_RECORD_ENABLED", False):
            return None
        import db
        today = today or date.today()
        warn_days = int(getattr(config, "EARNINGS_HELD_NO_DATE_WARN_DAYS", 60))
        sources = tuple(getattr(config, "EARNINGS_CADENCE_SOURCES", ("history", "calendar")))
        collapse = getattr(config, "EARNINGS_CADENCE_COLLAPSE_DAYS", 30)
        ctx = _earnings_check_context(sorted(checks), today)
        held = ctx["held"]
        per = {}
        for t, chk in sorted(checks.items()):
            prints = []
            if "history" in sources:
                prints += _cadence_prints(ctx.get("history", {}).get(t, []), today)
            if "calendar" in sources:
                prints += list(ctx.get("calendar_past", {}).get(t, []))
            cad = _cadence_estimate(prints, collapse)
            # The last print is the cadence's last kept print, so a moved
            # estimate in the history is not one and the WARNING and the
            # estimate agree; the plain max over both tables is kept beside it.
            lp = date.fromisoformat(cad["cadence_prints"][-1]) if cad["cadence_prints"] else None
            any_lp = ctx["last_print"].get(t)
            per[t] = {**chk, "has_future_row": ctx["has_future"].get(t),
                      "last_print": lp.isoformat() if lp else None,
                      "days_since_last_print": (today - lp).days if lp else None,
                      "last_print_source": "cadence_prints",
                      "last_print_max_any": any_lp.isoformat() if any_lp else None,
                      "held": (t in held) if held is not None else None, **cad}
        held_no_future = sorted(t for t, r in per.items()
                                if r["held"] and r["has_future_row"] is False)
        warned = [t for t in held_no_future
                  if per[t]["days_since_last_print"] is not None
                  and per[t]["days_since_last_print"] >= warn_days]
        if warned:
            log.warning(
                f"Earnings calendar: held name(s) with no future earnings date {warn_days}+ days "
                f"after the last print: "
                + "; ".join(f"{t} (last print {per[t]['last_print']}, "
                            f"{per[t]['days_since_last_print']} d; check {per[t]['result']})"
                            for t in warned))
        counts = {k: sum(1 for r in per.values() if r["result"] == k)
                  for k in ("future_date", "no_future_date", "error")}
        catalyst = {k: sum(1 for r in per.values() if r.get("catalyst_write") == k)
                    for k in ("ok", "no_event", "error")}
        extra = {"env": db.TRADING_ENV, "day": today.isoformat(),
                 "checked_at": datetime.now(timezone.utc).isoformat(), "checked": len(per),
                 "counts": counts, "tickers": per, "held_read": (
                     "ok" if held is not None else ("error" if ctx["error"] else "no_snapshot")),
                 "snapshot_age_min": ctx["snapshot_age_min"], "context_error": ctx["error"],
                 "held_no_future": held_no_future, "warned": warned, "warn_days": warn_days,
                 "catalyst_write_counts": catalyst, "cadence_sources": list(sources),
                 "cadence_collapse_days": collapse,
                 "cadence_estimated": sum(1 for r in per.values()
                                          if r["est_next_print_from_cadence"]),
                 "catalyst_supersede_window_days": supersede_window,
                 "catalyst_superseded_n": sum(
                     len((r.get("catalyst_superseded") or {}).get("superseded") or [])
                     for r in per.values()),
                 "catalyst_future_duplicates": catalyst_duplicates,
                 "catalyst_future_duplicates_n": (len(catalyst_duplicates)
                                                  if catalyst_duplicates is not None else None)}
        db.log_activity_direct(
            "earnings_calendar_check", "",
            f"earnings calendar check {today}: {counts['future_date']} with a future date, "
            f"{counts['no_future_date']} without, {counts['error']} errors",
            "negative" if warned else "neutral", extra)
        return extra
    except Exception as e:
        try:
            log.warning(f"earnings calendar check record failed: {type(e).__name__}")
        except Exception:
            pass
        return None


def _warn_catalyst_duplicates() -> list[str] | None:
    """Log tickers with more than one future un-superseded earnings row in
    the SQLite catalyst calendar. A moved date adds a row there (audit 16:53,
    A1653-1); with config.CATALYST_SUPERSEDE_MOVED_ESTIMATES on, the refresh
    supersedes the old one, so a name listed here is one that write missed.
    The brief doesn't show these rows (D5, 10-29). Log-only. Returns the
    "TICKER (dates)" strings, or None when the read failed."""
    try:
        from catalyst_service.storage import get_conn
        conn = get_conn()
        try:
            rows = conn.execute(
                "SELECT ticker, group_concat(event_date) FROM (SELECT * FROM catalyst_events ORDER BY event_date) "
                "WHERE event_type='earnings' AND event_date >= date('now') "
                "AND superseded_by IS NULL GROUP BY ticker HAVING count(*) > 1").fetchall()
        finally:
            conn.close()
    except Exception as e:
        log.warning(f"catalyst calendar duplicate check failed: {e}")
        return None
    dups = [f"{t} ({d})" for t, d in rows]
    if dups:
        log.warning(f"Catalyst calendar has {len(dups)} ticker(s) with two or more future "
                    f"earnings dates: {'; '.join(dups)}")
    return dups
