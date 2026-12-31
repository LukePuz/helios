"""Decisions whose results stay unscored until the study is registered.

Every readout or nightly record that compares a saved decision (a verdict, a
gate-blocked buy, a trade plan) with later prices asks this module first and
leaves out decisions made on or after config.OUTCOME_HOLD_FROM (New York
date). Decisions before that date are pilot data and are scored as before.

Nothing is lost by waiting: the decisions and the daily bars are both kept,
so the same numbers can be computed later. Nothing here is read by a verdict,
a gate, sizing or an order. The account's own closed trades are not covered:
the bot manages them, and their results are visible anyway.
"""
from __future__ import annotations

import logging
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

log = logging.getLogger(__name__)

NY = ZoneInfo("America/New_York")
DEFAULT_FROM = date(2027, 1, 1)   # used when the setting can't be read


def hold_from() -> date | None:
    """config.OUTCOME_HOLD_FROM as a date; None (the setting is None) scores
    everything. A missing or unreadable setting holds from DEFAULT_FROM."""
    try:
        from config import OUTCOME_HOLD_FROM as v
    except ImportError:
        return DEFAULT_FROM
    if v is None:
        return None
    try:
        return date.fromisoformat(str(v))
    except ValueError:
        log.warning(f"OUTCOME_HOLD_FROM is not a date; holding from {DEFAULT_FROM}")
        return DEFAULT_FROM


def held_back(when) -> bool:
    """True when a decision made at `when` must not be scored yet. `when` is a
    datetime (naive = UTC), a date (New York), or either as ISO text. A time
    that can't be read is held back."""
    start = hold_from()
    if start is None:
        return False
    try:
        if isinstance(when, str):
            when = (date.fromisoformat(when) if len(when) == 10
                    else datetime.fromisoformat(when.replace("Z", "+00:00")))
        if isinstance(when, datetime):
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            when = when.astimezone(NY).date()
        return when >= start
    except (TypeError, ValueError):
        return True


def scorable(rows, when) -> tuple[list, int]:
    """(rows that may be scored, how many were held back). when(row) gives the
    decision's time."""
    keep = [r for r in rows if not held_back(when(r))]
    return keep, len(rows) - len(keep)


def note(n: int) -> str:
    """One line for a readout, or "" when nothing was held back."""
    if not n:
        return ""
    return (f"Not scored: {n} decision(s) made on or after {hold_from()}. Results of those stay "
            "uncomputed until the study is registered (config.OUTCOME_HOLD_FROM).")
