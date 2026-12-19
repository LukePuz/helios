"""Scores for ranking names in the books, computed from the analyst's stored
verdict (signals.decision.model_output). Reads verdicts only; never changes
what the analyst sees.

Which scorer drives a book is a research choice, so every scorer is computed
and every book is planned under each of them; the records name the scorer.
"""

from __future__ import annotations

import math
from datetime import datetime, timezone

SUBSCORES = ("thesis_strength", "catalyst_quality", "valuation_risk_reward", "data_completeness")
SCORERS = ("conviction", "conviction_subscores", "conviction_udr")


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def features(verdict: dict) -> dict:
    """The numeric inputs of one get_latest_verdicts entry. conviction is
    the stored verdict's (0-10); sub-scores and the expected move come from
    model_output. udr = expected_return / |expected_downside| when both are
    present and the downside is negative."""
    mo = verdict.get("model_output") or {}
    conv = verdict.get("conviction")
    if conv is None:
        conv = _num(mo.get("conviction"))
    up = _num(mo.get("expected_return_pct"))
    down = _num(mo.get("expected_downside_pct"))
    udr = up / abs(down) if (up is not None and down is not None and down < 0) else None
    return {
        "conviction": _num(conv),
        "subscores": {k: _num(mo.get(k)) for k in SUBSCORES},
        "expected_return_pct": up,
        "expected_downside_pct": down,
        "udr": udr,
        "action": mo.get("action") or verdict.get("model_action"),
        "signal": verdict.get("signal"),
    }


def score(feat: dict, scorer: str) -> float | None:
    """None when the scorer's inputs are missing.
    conviction            the verdict's conviction.
    conviction_subscores  conviction + 0.1 x the sum of the four sub-scores
                          (breaks the many 5-7 ties without outranking a
                          full conviction step).
    conviction_udr        conviction x the upside/downside ratio, capped at
                          5 so one extreme estimate can't dominate."""
    c = feat.get("conviction")
    if c is None:
        return None
    if scorer == "conviction":
        return c
    if scorer == "conviction_subscores":
        subs = [v for v in feat["subscores"].values() if v is not None]
        if len(subs) < len(SUBSCORES):
            return None
        return c + 0.1 * sum(subs)
    if scorer == "conviction_udr":
        u = feat.get("udr")
        if u is None:
            return None
        return c * max(0.0, min(u, 5.0))
    raise ValueError(f"unknown scorer {scorer}")


def fresh(verdict: dict, max_age_days: float, now: datetime | None = None) -> bool:
    ts = verdict.get("timestamp")
    if ts is None:
        return False
    now = now or datetime.now(timezone.utc)
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=timezone.utc)
    return (now - ts).total_seconds() <= max_age_days * 86400
