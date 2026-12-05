"""Macro print reaction, record only (audit 2026-12-04 03:23 #2, roadmap 04gx).

On a jobs-report, CPI or FOMC day, the market's own move around the
release: for SPY, QQQ, TLT and the held names, the percent change from the
last 1-minute bar that started before the print to the bars at +5 and +15
minutes (+45 and +90 too for FOMC; Yahoo bars, pre-market rows included). One activity_feed row
(stage macro_print_reaction) per print. Returns only, no prices.

It is a consensus-free outcome measure for all three print types. Nothing
reads it; whether a reaction counts as a surprise, over which window and
which instruments, is Luke's (04gx options). Kept out of the brief: not an
agents.analyst._BRIEF_MODULES file.
"""
import logging
from datetime import date, datetime, timedelta, timezone

log = logging.getLogger(__name__)

STAGE = "macro_print_reaction"
BASE_TICKERS = ("SPY", "QQQ", "TLT")
PRINT_TIMES_ET = {"jobs_report": (8, 30), "cpi_release": (8, 30), "fomc_meeting": (14, 0)}
# Windows per print type. FOMC adds +45 and +90: the Chair's press
# conference starts at 14:30 and often moves more than the 14:00 statement
# (audit 2026-12-04 05:23 #1). Which window counts as "the surprise" is
# Luke's; recording more windows decides nothing.
WINDOWS_MIN = {"jobs_report": (5, 15), "cpi_release": (5, 15), "fomc_meeting": (5, 15, 45, 90)}
# The row is written once the last window's bar exists; a run more than
# this many minutes past the last window skips it (a late worker doesn't
# record a different window).
MAX_LAG_PAST_LAST_MIN = 45


def _et():
    from zoneinfo import ZoneInfo
    return ZoneInfo("America/New_York")


def prints_today(today: date) -> list:
    """Print types dated today: jobs/CPI from macro_outcome, FOMC from the
    calendar's FOMC tables."""
    from ingestion import macro_calendar as mc
    from ingestion import macro_outcome
    out = list(macro_outcome.print_types_today(today))
    d = today.isoformat()
    fomc = list(getattr(mc, "FOMC_2026", [])) + list(getattr(mc, "FOMC_2027", []))
    if any(row[0] == d for row in fomc):
        out.append("fomc_meeting")
    return out


def reaction(bars, print_at, windows=(5, 15)) -> dict:
    """Percent moves from the last bar that started before print_at to the
    last bar started at or before print_at + each window, with how stale
    each bar is (audit 2026-12-04 05:23 #2): base_age_min (print time minus
    the base bar's start), lag_{w}m_min (target minus the window bar's
    start) and bars_in_window (bars after the base up to the last window).
    Pre-market bars can be sparse (TLT, small caps); no staleness bound is
    applied here. Never raises."""
    from quote_fallback import last_minute_close
    out = {"base_bar": None, "base_age_min": None, "bars_in_window": None, "error": None}
    try:
        p0, b0 = last_minute_close(bars, print_at - timedelta(minutes=1))
        out["base_bar"] = b0
        if b0:
            out["base_age_min"] = round((print_at - datetime.fromisoformat(b0)).total_seconds() / 60, 1)
            end = print_at + timedelta(minutes=max(windows))
            idx = bars.index
            out["bars_in_window"] = int(((idx > datetime.fromisoformat(b0)) & (idx <= end)).sum())
        for w in windows:
            target = print_at + timedelta(minutes=w)
            p, b = last_minute_close(bars, target)
            ok = p0 and p and b and b0 and b > b0
            out[f"ret_{w}m_pct"] = round((p / p0 - 1) * 100, 3) if ok else None
            out[f"bar_{w}m"] = b
            out[f"lag_{w}m_min"] = (round((target - datetime.fromisoformat(b)).total_seconds() / 60, 1)
                                    if b else None)
        if p0 is None:
            out["error"] = "no_base_bar"
    except Exception as e:
        out["error"] = type(e).__name__
    return out


def _held() -> list:
    try:
        import tasks
        return sorted(tasks._held_tickers())
    except Exception:
        return []


def record(now=None, fetch=None, held=None, write=None) -> list:
    """One row per print whose last window's bar has started and that is at
    most MAX_LAG_PAST_LAST_MIN minutes past it. [] when there is none. Never raises."""
    rows = []
    try:
        now = (now or datetime.now(timezone.utc)).astimezone(_et())
        for kind in prints_today(now.date()):
            h, m = PRINT_TIMES_ET[kind]
            print_at = now.replace(hour=h, minute=m, second=0, microsecond=0)
            windows = WINDOWS_MIN[kind]
            lag = (now - print_at).total_seconds() / 60
            if lag < max(windows) or lag > max(windows) + MAX_LAG_PAST_LAST_MIN:
                continue
            if fetch is None:
                from quote_fallback import minute_bars as fetch
            held_now = list(held if held is not None else _held())
            tickers = list(BASE_TICKERS) + [t for t in held_now if t not in BASE_TICKERS]
            per = {}
            for t in tickers:          # one at a time: yfinance is not thread-safe here
                try:
                    per[t] = reaction(fetch(t), print_at, windows)
                except Exception as e:
                    per[t] = {"error": type(e).__name__}
            try:
                import db
                env = getattr(db, "TRADING_ENV", None)
            except Exception:
                env = None
            rec = {"print_type": kind, "print_at": print_at.isoformat(), "run_lag_min": round(lag, 1),
                   "windows_min": list(windows), "source": "yahoo_1m", "held": held_now,
                   "env": env, "tickers": per}
            msg = "; ".join(f"{t} " + "/".join(str(v.get(f"ret_{w}m_pct")) for w in windows) + "%"
                            for t, v in per.items())
            log.info(f"Macro print reaction ({kind}, +{'/+'.join(map(str, windows))} min): {msg}")
            if write is None:
                import db
                write = db.log_activity
            write(STAGE, "MACRO", f"{kind} +{'/+'.join(map(str, windows))}m: {msg}"[:500], "neutral", extra=rec)
            rows.append(rec)
    except Exception as e:
        log.warning(f"Macro print reaction record failed: {type(e).__name__}")
    return rows
