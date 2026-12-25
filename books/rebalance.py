"""Carry a long-only book forward from day to day (pure; no DB, no broker).

books/planner.py picks a fresh target every night. This turns the change
from what is held to that target into whole-share orders, so the number of
trades a book would really make can be counted, and the same function can
drive a paper account later.

orders(): sells first, then buys by target weight while cash lasts.
  - a held name that left the target is sold in full;
  - a new target name is bought at its planned shares;
  - a name in both is trimmed or added to only when its weight is off the
    target by more than the band: the larger of band_rel x target and
    band_abs points. The band is a parameter: 0 trades every whole-share gap.
simulate(): orders decided on a session's closes fill at the next session's
open. Fills are free of cost and slippage; the order count is returned so a
cost can be applied. A price missing on the fill day cancels the order; a
missing close keeps the last one. Prices must be on one split basis.
"""

from __future__ import annotations

import math


def _ok(x) -> bool:
    try:
        return x is not None and math.isfinite(float(x)) and float(x) > 0
    except (TypeError, ValueError):
        return False


def nav(shares: dict[str, int], cash: float, prices: dict[str, float]) -> float:
    return cash + sum(n * prices[t] for t, n in shares.items())


def orders(shares: dict[str, int], cash: float, targets: list[dict], prices: dict[str, float],
           band_rel: float = 0.0, band_abs: float = 0.0) -> list[dict]:
    """targets: [{"ticker", "shares", "target_pct"}] at this account size.
    prices: a price for every held name (and any target to be bought).
    Returns [{"ticker", "side", "shares", "why", "drift_pct"}]."""
    value = nav(shares, cash, prices)
    if value <= 0:
        return []
    want = {t["ticker"]: t for t in targets if int(t.get("shares") or 0) > 0}
    sells, buys = [], []
    for t, n in sorted(shares.items()):
        if n > 0 and t not in want:
            sells.append({"ticker": t, "side": "SELL", "shares": n, "why": "left_target",
                          "drift_pct": round(100 * n * prices[t] / value, 3)})
    for t, w in want.items():
        if not _ok(prices.get(t)):
            continue
        have, goal = shares.get(t, 0), int(w["shares"])
        target = float(w["target_pct"])
        drift = 100 * have * prices[t] / value - target
        if have == 0:
            buys.append((target, {"ticker": t, "side": "BUY", "shares": goal, "why": "new_name",
                                  "drift_pct": round(drift, 3)}))
        elif goal != have and abs(drift) > max(band_rel * target, band_abs):
            if goal < have and drift > 0:
                sells.append({"ticker": t, "side": "SELL", "shares": have - goal, "why": "over_target",
                              "drift_pct": round(drift, 3)})
            elif goal > have and drift < 0:
                buys.append((target, {"ticker": t, "side": "BUY", "shares": goal - have,
                                      "why": "under_target", "drift_pct": round(drift, 3)}))
    room = cash + sum(o["shares"] * prices[o["ticker"]] for o in sells)
    out = list(sells)
    for _, o in sorted(buys, key=lambda x: (-x[0], x[1]["ticker"])):
        n = min(o["shares"], int((room + 1e-9) // prices[o["ticker"]]))
        if n > 0:
            out.append({**o, "shares": n})
            room -= n * prices[o["ticker"]]
    return out


def simulate(targets_by_day: dict[str, list[dict]], sessions: list[str], opens: dict[str, dict[str, float]],
             closes: dict[str, dict[str, float]], start_value: float, band_rel: float = 0.0,
             band_abs: float = 0.0, every: int = 1) -> dict:
    """targets_by_day: {session: targets}; sessions: every session in order;
    opens, closes: {session: {ticker: price}}. every: decide on every n-th
    session that has a target (5 is about weekly). Starts in cash on the
    first target day. Returns {"days": [...], "orders": n, "turnover_pct",
    "unfilled": n, "shares", "cash"}; each day has date, filled orders
    (with their price), names held, invested_pct and value."""
    shares: dict[str, int] = {}
    cash, last, pending = float(start_value), {}, []
    days, n_orders, traded, unfilled, seen = [], 0, 0.0, 0, 0
    if not targets_by_day:
        return {"days": [], "orders": 0, "turnover_pct": 0.0, "unfilled": 0, "shares": {}, "cash": cash}
    for s in (x for x in sessions if x >= min(targets_by_day)):
        filled = []
        for o in pending:                         # sells come first in the list
            px = (opens.get(s) or {}).get(o["ticker"])
            if not _ok(px):
                unfilled += 1
                continue
            px, n = float(px), o["shares"]
            if o["side"] == "SELL":
                n = min(n, shares.get(o["ticker"], 0))
                cash += n * px
                shares[o["ticker"]] = shares.get(o["ticker"], 0) - n
            else:                                 # the open may be above the close it was sized on
                n = min(n, int((cash + 1e-9) // px))
                cash -= n * px
                shares[o["ticker"]] = shares.get(o["ticker"], 0) + n
            if n > 0:
                filled.append({**o, "shares": n, "price": px})
                traded += n * px
            else:
                unfilled += 1
            last[o["ticker"]] = px
        shares = {t: n for t, n in shares.items() if n > 0}
        pending = []
        last.update({t: float(p) for t, p in (closes.get(s) or {}).items() if _ok(p)})
        value = nav(shares, cash, last)
        n_orders += len(filled)
        days.append({"date": s, "filled": filled, "names": len(shares), "value": value,
                     "invested_pct": round(100 * (1 - cash / value), 2) if value > 0 else None})
        if s in targets_by_day:
            if seen % every == 0:
                pending = orders(shares, cash, targets_by_day[s], last, band_rel, band_abs)
            seen += 1
    mean = sum(d["value"] for d in days) / len(days) if days else start_value
    return {"days": days, "orders": n_orders, "turnover_pct": round(100 * traded / mean, 2),
            "unfilled": unfilled, "shares": shares, "cash": cash}
