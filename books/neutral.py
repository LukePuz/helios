"""Betas from cached daily closes, for beta-neutral hedge ratios."""

from __future__ import annotations

import math


def daily_returns(bars: list[dict]) -> dict:
    """{date: close-to-close return} from price_history bars (oldest first).
    Non-finite or non-positive closes break the chain at that bar."""
    out = {}
    prev = None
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
            out[b["date"]] = c / prev - 1
        prev = c
    return out


def beta(stock_bars: list[dict], bench_bars: list[dict], lookback: int = 126,
         min_obs: int = 40, shrink: float = 0.0) -> float | None:
    """OLS beta of the stock's daily returns on the benchmark's over the last
    `lookback` common dates; None below min_obs. shrink pulls the estimate
    toward 1 (b' = (1-shrink) b + shrink)."""
    rs, rb = daily_returns(stock_bars), daily_returns(bench_bars)
    dates = sorted(set(rs) & set(rb))[-lookback:]
    if len(dates) < min_obs:
        return None
    xs = [rb[d] for d in dates]
    ys = [rs[d] for d in dates]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    vx = sum((x - mx) ** 2 for x in xs)
    if vx <= 0:
        return None
    b = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / vx
    return (1 - shrink) * b + shrink
