"""Macro print outcome, record only (audit 2026-12-04 01:23 #1, roadmap 04gw).

The macro calendar knows when a jobs report or CPI release happens, but
nothing records what it said: the brief's FRED block has no payrolls or
wages, and dates monthly values by the period they cover. On a print day
this fetches the release's headline series shortly after 08:30 ET and
writes an activity_feed row (stage macro_print_outcome) with each series'
latest value, the prior value and the change.

FRED often posts after 08:30, so each series carries the period the print
covers (expected_period, from the calendar's month column) and released:
whether FRED's latest observation is that period. A fetch failure
(fetch_failed) is kept apart from an empty answer (no_data). The 08:35 and
08:50 runs always write; the 09:20 run writes only if a series was still
unreleased or failed at the last run (audit 2026-12-04 03:23 #1; the
state is shared through Redis, 05:23 #3).

Nothing reads it: it is kept out of the brief and out of sizing. Whether
an outcome should reach the analyst, and what counts as a surprise, are
Luke's (04gw options). This module is deliberately not part of
agents.analyst._BRIEF_MODULES and does not edit ingestion/macro.py.
"""
import logging
from datetime import date, datetime

log = logging.getLogger(__name__)

STAGE = "macro_print_outcome"

# The headline series of each timed print type (FRED ids).
PRINT_SERIES = {
    "jobs_report": ("PAYEMS", "UNRATE", "CES0500000003"),
    "cpi_release": ("CPIAUCSL", "CPILFESL"),
}

# Set by record(): whether every series of today's print came back
# released. Kept in Redis (helios:macro_outcome:<day>:complete), since the
# 08:35, 08:50 and 09:20 runs land in different prefork children (audit
# 2026-12-04 05:23 #3); _LAST is the in-process fallback when Redis can't
# be read.
_LAST = {"day": None, "complete": None}
_KEY = "helios:macro_outcome:{day}:complete"


def _set_complete(day: str, complete: bool) -> None:
    _LAST.update(day=day, complete=complete)
    try:
        import stop_lock
        stop_lock._redis().set(_KEY.format(day=day), "1" if complete else "0", ex=86400)
    except Exception:
        pass


def _was_complete(day: str):
    """True / False from the last run today (any worker), None if unknown."""
    try:
        import stop_lock
        v = stop_lock._redis().get(_KEY.format(day=day))
        if v is not None:
            return (v.decode() if isinstance(v, bytes) else str(v)) == "1"
    except Exception:
        pass
    return _LAST["complete"] if _LAST["day"] == day else None


def _period(month_covered: str) -> str | None:
    """'Nov 2026' -> '2026-11-01' (FRED's date for a monthly observation)."""
    try:
        return datetime.strptime(month_covered.strip(), "%b %Y").strftime("%Y-%m-01")
    except Exception:
        return None


def prints_today(today: date | None = None) -> list:
    """[(print_type, expected_period)] dated today in the macro calendar."""
    from ingestion import macro_calendar as mc
    d = (today or date.today()).isoformat()
    out = []
    for row in list(getattr(mc, "JOBS_REPORT_2026", [])) + list(getattr(mc, "JOBS_REPORT_2027", [])):
        if row[0] == d:
            out.append(("jobs_report", _period(row[1])))
    for row in list(getattr(mc, "CPI_2026", [])) + list(getattr(mc, "CPI_2027", [])):
        if row[0] == d:
            out.append(("cpi_release", _period(row[1])))
    return out


def print_types_today(today: date | None = None) -> list:
    return [k for k, _ in prints_today(today)]


def _fetch(series_id: str) -> tuple:
    """(observations, failed) from FRED. Uses ingestion.macro's key and URL
    without editing that module."""
    import requests
    from ingestion import macro
    if not macro.FRED_API_KEY:
        return [], True
    try:
        resp = requests.get(macro.FRED_BASE, timeout=10, params={
            "series_id": series_id, "api_key": macro.FRED_API_KEY, "file_type": "json",
            "sort_order": "desc", "limit": 4})
        resp.raise_for_status()
        return resp.json().get("observations", []), False
    except Exception as e:
        status = getattr(getattr(e, "response", None), "status_code", None)
        log.warning(f"Macro print outcome: FRED fetch failed for {series_id}: {type(e).__name__}"
                    + (f" (HTTP {status})" if status else ""))
        return [], True


def series_outcome(series_id: str, expected_period: str | None = None, fetch=None) -> dict:
    """Latest and prior observation of a monthly FRED series, whether the
    latest is the expected period, and the change (level and percent).
    Never raises."""
    try:
        obs, failed = (fetch or _fetch)(series_id)
        if failed:
            return {"series": series_id, "value": None, "released": False, "error": "fetch_failed",
                    "expected_period": expected_period}
        obs = [o for o in (obs or []) if o.get("value") not in (".", None, "")]
        obs.sort(key=lambda o: o["date"], reverse=True)
        if not obs:
            return {"series": series_id, "value": None, "released": False, "error": "no_data",
                    "expected_period": expected_period}
        latest = float(obs[0]["value"])
        out = {"series": series_id, "date": obs[0]["date"], "value": latest,
               "expected_period": expected_period,
               "released": expected_period is not None and obs[0]["date"] == expected_period,
               "prior_date": None, "prior": None, "change": None, "pct_change": None}
        if len(obs) > 1:
            prior = float(obs[1]["value"])
            out.update(prior_date=obs[1]["date"], prior=prior, change=round(latest - prior, 4),
                       pct_change=round((latest / prior - 1) * 100, 4) if prior else None)
        return out
    except Exception as e:
        return {"series": series_id, "value": None, "released": False, "error": type(e).__name__,
                "expected_period": expected_period}


def record(today: date | None = None, fetch=None, write=None, only_if_incomplete: bool = False):
    """One row per call on a print day; None (nothing fetched) otherwise, or
    when only_if_incomplete and the last run today had every series
    released. Never raises."""
    try:
        today = today or date.today()
        prints = prints_today(today)
        if not prints:
            return None
        if only_if_incomplete and _was_complete(today.isoformat()):
            return None
        rows = [series_outcome(s, period, fetch) for kind, period in prints for s in PRINT_SERIES[kind]]
        complete = all(r.get("released") for r in rows)
        kinds = [k for k, _ in prints]
        try:
            import db
            env = getattr(db, "TRADING_ENV", None)
        except Exception:
            env = None
        rec = {"print_types": kinds, "expected_periods": [p for _, p in prints],
               "all_released": complete, "rerun": only_if_incomplete, "env": env, "series": rows}
        msg = "; ".join(f"{r['series']} {r.get('date')} {r.get('value')} "
                        f"({'released' if r.get('released') else r.get('error') or 'not yet released'})"
                        for r in rows)
        log.info(f"Macro print outcome ({', '.join(kinds)}): {msg}")
        if write is None:
            import db
            write = db.log_activity
        ok = write(STAGE, "MACRO", f"{', '.join(kinds)}: {msg}"[:500], "neutral", extra=rec)
        # Only a landed write marks the day complete, so a spilled 08:50 row
        # doesn't skip the 09:20 rerun (audit 2026-12-04 07:23 #2a).
        _set_complete(today.isoformat(), complete and ok is not False)
        return rec
    except Exception as e:
        log.warning(f"Macro print outcome record failed: {type(e).__name__}")
        return {"error": type(e).__name__}
