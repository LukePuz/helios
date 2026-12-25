"""Daily return series and summary statistics for the books and the account
(pure; the readout script supplies the rows).

Book series: a plan recorded on session d (built on d's closes) is held from
close(d) to close(next session). Its return on the next session is
sum_i w_i x r_i over its holdings, w_i the recorded signed weight (short
negative), r_i the name's close-to-close return. The rest of the book is
cash at 0. Shorts can pay a borrow fee (annual percent, charged per session on
the short weight as fee/252): the rate recorded on the plan's day when there is
one, else a flat fallback (default 0). The readout says how many short
name-days had a recorded rate.

Account series: the last in-session snapshot value per session, close to
close. Days where the value moved much more than the positions could explain
are flagged as possible deposits or withdrawals instead of being treated as
returns.
"""

from __future__ import annotations

import math
from datetime import date


def returns_from_closes(bars: list[dict]) -> dict[str, float]:
    out, prev = {}, None
    for b in bars:
        c = b.get("close")
        try:
            c = float(c)
        except (TypeError, ValueError):
            c = None
        if c is None or not math.isfinite(c) or c <= 0:
            prev = None
            continue
        if prev is not None:
            out[str(b["date"])] = c / prev - 1
        prev = c
    return out


def book_series(plans_by_date: dict[str, list[dict]], name_returns: dict[str, dict[str, float]],
                sessions: list[str], borrow_fee_pct_annual: float = 0.0,
                borrow_rates: dict[str, dict[str, float]] | None = None,
                fee_use: dict[str, int] | None = None) -> dict[str, float]:
    """plans_by_date: {session: holdings} (each holding: ticker, weight_pct).
    sessions: every session date in order (from the benchmark's bars). The
    plan of the latest session strictly before s sets s's return; a held name
    with no return on s (missing bar) contributes 0 and is not dropped
    silently: see missing_returns. borrow_rates: {plan day: {ticker: annual
    percent}}. fee_use, when given, counts short name-days charged at a
    "recorded" rate or at the "fallback"."""
    out = {}
    plan_days = sorted(plans_by_date)
    j = -1
    for s in sessions:
        while j + 1 < len(plan_days) and plan_days[j + 1] < s:
            j += 1
        if j < 0:
            continue
        r = 0.0
        for h in plans_by_date[plan_days[j]]:
            w = float(h["weight_pct"]) / 100.0
            rr = name_returns.get(h["ticker"], {}).get(s)
            if rr is not None:
                r += w * rr
            if w < 0:
                fee = (borrow_rates or {}).get(plan_days[j], {}).get(h["ticker"])
                if fee_use is not None:
                    k = "recorded" if fee is not None else "fallback"
                    fee_use[k] = fee_use.get(k, 0) + 1
                r -= abs(w) * (borrow_fee_pct_annual if fee is None else fee) / 100.0 / 252.0
        out[s] = r
    return out


def missing_returns(plans_by_date, name_returns, sessions) -> list[tuple[str, str]]:
    miss = []
    plan_days = sorted(plans_by_date)
    j = -1
    for s in sessions:
        while j + 1 < len(plan_days) and plan_days[j + 1] < s:
            j += 1
        if j < 0:
            continue
        for h in plans_by_date[plan_days[j]]:
            if name_returns.get(h["ticker"], {}).get(s) is None:
                miss.append((s, h["ticker"]))
    return miss


def account_series(values_by_session: dict[str, float], flow_flag_pct: float = 8.0,
                   sessions: list[str] | None = None
                   ) -> tuple[dict[str, float], list[str], dict[str, str]]:
    """Returns of the account value between consecutive recorded sessions.
    A move above flow_flag_pct is returned in the flagged list and left out
    (a likely deposit or withdrawal; the snapshots carry no cash flow
    record). The third value maps each return's end date to its start date:
    when sessions is given and recorded sessions are missing in between, the
    return spans more than one session, and benchmarks must be compounded
    over the same span (interval_returns)."""
    days = sorted(values_by_session)
    out, flagged, starts = {}, [], {}
    for a, b in zip(days, days[1:]):
        va, vb = values_by_session[a], values_by_session[b]
        if not va or va <= 0 or vb is None:
            continue
        r = vb / va - 1
        if abs(r) * 100 > flow_flag_pct:
            flagged.append(b)
            continue
        out[b] = r
        starts[b] = a
    return out, flagged, starts


def interval_returns(daily: dict[str, float], starts: dict[str, str],
                     sessions: list[str]) -> dict[str, float]:
    """A daily series compounded over each (start, end] span in starts."""
    out = {}
    for end, start in starts.items():
        tot, any_day = 1.0, False
        for s in sessions:
            if start < s <= end and s in daily:
                tot *= 1 + daily[s]
                any_day = True
        if any_day:
            out[end] = tot - 1
    return out


def single_session(starts: dict[str, str], sessions: list[str]) -> set[str]:
    """End dates whose span covers exactly one session."""
    idx = {s: i for i, s in enumerate(sessions)}
    return {e for e, s in starts.items() if e in idx and s in idx and idx[e] - idx[s] == 1}


def stats(series: dict[str, float], bench: dict[str, dict[str, float]] | None = None,
          rf_daily: dict[str, float] | None = None) -> dict:
    """Summary of a daily series: n, total return (compounded), annualized
    volatility, Sharpe (on excess over rf when given, else raw), max drawdown,
    share of up days; per benchmark: its total over the same days, beta,
    correlation, tracking error and information ratio of the difference."""
    days = sorted(series)
    n = len(days)
    if n == 0:
        return {"n": 0}
    r = [series[d] for d in days]
    total = 1.0
    peak, mdd = 1.0, 0.0
    for x in r:
        total *= 1 + x
        peak = max(peak, total)
        mdd = min(mdd, total / peak - 1)
    mean = sum(r) / n
    sd = math.sqrt(sum((x - mean) ** 2 for x in r) / (n - 1)) if n > 1 else float("nan")
    ex = [series[d] - (rf_daily or {}).get(d, 0.0) for d in days]
    exm = sum(ex) / n
    exsd = math.sqrt(sum((x - exm) ** 2 for x in ex) / (n - 1)) if n > 1 else float("nan")
    out = {"n": n, "start": days[0], "end": days[-1],
           "total_return_pct": 100 * (total - 1),
           "ann_vol_pct": 100 * sd * math.sqrt(252) if n > 1 else None,
           "sharpe": (exm / exsd * math.sqrt(252)) if n > 1 and exsd > 0 else None,
           "max_drawdown_pct": 100 * mdd,
           "up_day_share": sum(1 for x in r if x > 0) / n,
           "bench": {}}
    for name, b in (bench or {}).items():
        common = [d for d in days if d in b]
        if len(common) < 3:
            continue
        x = [b[d] for d in common]
        y = [series[d] for d in common]
        mx, my = sum(x) / len(x), sum(y) / len(y)
        vx = sum((v - mx) ** 2 for v in x)
        vy = sum((v - my) ** 2 for v in y)
        cov = sum((a - mx) * (c - my) for a, c in zip(x, y))
        diff = [c - a for a, c in zip(x, y)]
        md = sum(diff) / len(diff)
        te = math.sqrt(sum((v - md) ** 2 for v in diff) / (len(diff) - 1))
        bt = 1.0
        for v in x:
            bt *= 1 + v
        out["bench"][name] = {
            "n": len(common),
            "bench_total_return_pct": 100 * (bt - 1),
            "beta": cov / vx if vx > 0 else None,
            "corr": cov / math.sqrt(vx * vy) if vx > 0 and vy > 0 else None,
            "tracking_error_ann_pct": 100 * te * math.sqrt(252),
            "info_ratio": (md / te * math.sqrt(252)) if te > 0 else None,
        }
    return out


def to_dates(series: dict[str, float]) -> dict[date, float]:
    return {date.fromisoformat(d): v for d, v in series.items()}
