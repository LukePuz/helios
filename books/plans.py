"""Target books from scores and prices, at a given account size (pure
functions: no DB, no broker).

portfolio  long-only, the top N names by score, weights rising with score
           (the lowest pick still gets a weight: low conviction means a small
           position, not none), floor and cap per name, a cash buffer, then
           whole-share rounding.
pairs      within each industry group: long the best-scored name, short the
           worst-scored one. Each pair is sized dollar-neutral and
           beta-neutral; both are recorded.
rank_ls    across the universe: scores demeaned within industry, long the top
           K, short the bottom K, weights proportional to the demeaned score,
           dollar-neutral; a beta-neutral scaling of the short leg is recorded
           next to it.

Whole shares only: IBKR rejects fractional and cash-quantity orders from
the API on this account (error 10243 / 10244, checked 2026-12-18).
Shorting needs a margin account with at least REG_T_MIN_EQUITY; below it the
short legs are planned and marked short_allowed=False.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, asdict

REG_T_MIN_EQUITY = 2000.0


@dataclass
class Holding:
    ticker: str
    side: str                 # "LONG" | "SHORT"
    shares: int
    weight_pct: float         # shares x price / nav, signed (short negative), in percent
    target_pct: float         # before rounding, signed, percent
    score: float | None = None
    group: str | None = None


@dataclass
class Plan:
    book: str
    nav: float
    holdings: list[Holding] = field(default_factory=list)
    dropped: list[dict] = field(default_factory=list)
    pairs: list[dict] = field(default_factory=list)
    short_allowed: bool = True
    notes: list[str] = field(default_factory=list)

    def gross_pct(self) -> float:
        return sum(abs(h.weight_pct) for h in self.holdings)

    def net_pct(self) -> float:
        return sum(h.weight_pct for h in self.holdings)

    def to_record(self) -> dict:
        """Percent, shares and scores only: no dollar amounts."""
        return {
            "book": self.book,
            "holdings": [asdict(h) for h in self.holdings],
            "dropped": self.dropped,
            "pairs": self.pairs,
            "short_allowed": self.short_allowed,
            "n_long": sum(1 for h in self.holdings if h.side == "LONG"),
            "n_short": sum(1 for h in self.holdings if h.side == "SHORT"),
            "gross_pct": round(self.gross_pct(), 4),
            "net_pct": round(self.net_pct(), 4),
            "notes": self.notes,
        }


def _ranked(scores: dict[str, float]) -> list[tuple[str, float]]:
    return sorted(((t, s) for t, s in scores.items() if s is not None and math.isfinite(s)),
                  key=lambda x: (-x[1], x[0]))


def _clip_normalise(w: dict[str, float], total: float, floor: float, cap: float,
                    iters: int = 50) -> dict[str, float]:
    """Scale weights to sum to `total` with each in [floor, cap]. The cap is
    hard: when n x cap < total every name sits at the cap and the rest stays
    cash. The floor gives way when n x floor > total."""
    w = dict(w)
    if not w:
        return w
    n = len(w)
    floor = min(floor, total / n)
    if n * cap <= total:
        return {t: cap for t in w}
    for _ in range(iters):
        s = sum(w.values())
        if s <= 0:
            w = {t: total / n for t in w}
            s = total
        w = {t: v * total / s for t, v in w.items()}
        clipped = {t: min(max(v, floor), cap) for t, v in w.items()}
        if all(abs(clipped[t] - w[t]) < 1e-12 for t in w):
            return w
        fixed = {t: v for t, v in clipped.items() if v in (floor, cap)}
        free = [t for t in w if t not in fixed]
        rest = total - sum(fixed.values())
        if not free or rest <= 0:
            return clipped
        fs = sum(w[t] for t in free)
        w = {**fixed, **{t: w[t] * rest / fs for t in free}}
    return w


def plan_portfolio(scores: dict[str, float], prices: dict[str, float], nav: float, *,
                   n_target: int = 15, floor_pct: float = 3.0, cap_pct: float = 15.0,
                   cash_buffer_pct: float = 5.0, gamma: float = 1.0,
                   groups: dict[str, str] | None = None) -> Plan:
    """Long-only target book. Weight_i is proportional to
    (score_i - min selected score + 1)^gamma, so the lowest selected name
    keeps a positive weight; then floor/cap and the cash buffer. A name whose
    single share is above the cap is left out before weighting
    ("one_share_above_cap"), so its budget goes to the others. Rounding:
    floor(target x nav / price) shares, at least 1. If that overspends the
    budget, shares are taken back from the most overweight names first."""
    plan = Plan("portfolio", nav)
    ranked = []
    for t, s in _ranked(scores):
        p = prices.get(t)
        if not (p and p > 0):
            plan.dropped.append({"ticker": t, "reason": "no_price", "score": s})
        elif nav > 0 and p / nav > cap_pct / 100.0:
            plan.dropped.append({"ticker": t, "reason": "one_share_above_cap", "score": s,
                                 "one_share_pct": round(100 * p / nav, 2)})
        else:
            ranked.append((t, s))
    picks = ranked[:n_target]
    for t, s in ranked[n_target:]:
        plan.dropped.append({"ticker": t, "reason": "below_top_n", "score": s})
    if not picks or nav <= 0:
        return plan
    smin = min(s for _, s in picks)
    raw = {t: (s - smin + 1.0) ** gamma for t, s in picks}
    budget = 1.0 - cash_buffer_pct / 100.0
    target = _clip_normalise(raw, budget, floor_pct / 100.0, cap_pct / 100.0)
    shares = {}
    for t, _ in picks:
        p = prices[t]
        n = int(math.floor(target[t] * nav / p + 1e-9))
        shares[t] = max(n, 1)      # one share is within the cap (checked above)
    spend = lambda: sum(shares[t] * prices[t] for t in shares)
    while shares and spend() > budget * nav + 1e-6:
        worst = max(shares, key=lambda t: shares[t] * prices[t] / nav - target[t])
        shares[worst] -= 1
        if shares[worst] == 0:
            del shares[worst]
            plan.dropped.append({"ticker": worst, "reason": "budget", "score": dict(picks)[worst]})
    sc = dict(picks)
    for t in sorted(shares, key=lambda t: (-sc[t], t)):
        plan.holdings.append(Holding(t, "LONG", shares[t], 100 * shares[t] * prices[t] / nav,
                                     100 * target[t], sc[t], (groups or {}).get(t)))
    return plan


def _leg_shares(budget: float, price: float) -> int:
    return int(math.floor(budget / price + 1e-9)) if price > 0 else 0


def plan_pairs(scores: dict[str, float], prices: dict[str, float], groups: dict[str, str],
               betas: dict[str, float | None], nav: float, *, gross_pct: float = 100.0,
               min_spread: float = 0.0, hedge: str = "dollar") -> Plan:
    """One pair per industry group with at least two scored, priced names:
    long the top score, short the bottom score, when the spread exceeds
    min_spread (ties make no pair). The book's gross is split evenly across
    pairs; each pair's half-budget sets the short leg in whole shares, and
    the long leg is matched to the short leg's notional (hedge="dollar") or
    to its beta exposure (hedge="beta": long notional = short notional x
    beta_short / beta_long; falls back to dollar when a beta is missing).
    The short leg is sized first because it is the constrained one."""
    plan = Plan(f"pairs_{hedge}", nav, short_allowed=nav >= REG_T_MIN_EQUITY)
    by_group: dict[str, list[tuple[str, float]]] = {}
    for t, s in _ranked(scores):
        g = groups.get(t)
        if not g:
            plan.dropped.append({"ticker": t, "reason": "no_group", "score": s})
            continue
        if not (prices.get(t) and prices[t] > 0):
            plan.dropped.append({"ticker": t, "reason": "no_price", "score": s})
            continue
        by_group.setdefault(g, []).append((t, s))
    cands = []
    for g, members in sorted(by_group.items()):
        if len(members) < 2:
            continue
        (lt, ls), (st, ss) = members[0], members[-1]
        spread = ls - ss
        if spread <= min_spread:
            plan.pairs.append({"group": g, "long": lt, "short": st, "spread": spread,
                               "status": "spread_too_small"})
            continue
        cands.append((g, lt, ls, st, ss, spread))
    if not cands or nav <= 0:
        return plan
    leg_budget = nav * gross_pct / 100.0 / len(cands) / 2.0
    for g, lt, ls, st, ss, spread in cands:
        ps, pl = prices[st], prices[lt]
        n_s = _leg_shares(leg_budget, ps)
        rec = {"group": g, "long": lt, "short": st, "spread": spread, "hedge": hedge}
        if n_s == 0:
            plan.pairs.append({**rec, "status": "short_leg_unaffordable",
                               "one_share_pct": round(100 * ps / nav, 2)})
            continue
        short_notional = n_s * ps
        ratio = 1.0
        if hedge == "beta":
            bl, bs = betas.get(lt), betas.get(st)
            if bl and bs and bl > 0 and bs > 0:
                ratio = bs / bl
            else:
                rec["beta_fallback"] = "dollar"
        n_l = int(round(short_notional * ratio / pl))
        if n_l == 0:
            plan.pairs.append({**rec, "status": "long_leg_rounds_to_zero"})
            continue
        long_w, short_w = 100 * n_l * pl / nav, -100 * n_s * ps / nav
        bl, bs = betas.get(lt), betas.get(st)
        net_beta = (long_w * bl + short_w * bs) / 100 if (bl is not None and bs is not None) else None
        plan.holdings.append(Holding(lt, "LONG", n_l, long_w, 100 * leg_budget * ratio / nav, ls, g))
        plan.holdings.append(Holding(st, "SHORT", n_s, short_w, -100 * leg_budget / nav, ss, g))
        plan.pairs.append({**rec, "status": "planned", "long_shares": n_l, "short_shares": n_s,
                           "long_pct": round(long_w, 4), "short_pct": round(short_w, 4),
                           "net_pct": round(long_w + short_w, 4),
                           "net_beta_pct": round(net_beta * 100, 4) if net_beta is not None else None})
    return plan


def plan_rank_ls(scores: dict[str, float], prices: dict[str, float], groups: dict[str, str],
                 betas: dict[str, float | None], nav: float, *, k: int = 5,
                 gross_pct: float = 100.0, hedge: str = "dollar") -> Plan:
    """Scores are demeaned within each industry group (groups of one carry
    no relative information and are left out). Long the K highest demeaned
    scores above zero, short the K lowest below zero, weights proportional to
    |demeaned score| within each leg, each leg half the gross. hedge="beta"
    rescales the short leg so its beta exposure matches the long leg's
    (needs every leg beta; otherwise falls back to dollar)."""
    plan = Plan(f"rank_ls_{hedge}", nav, short_allowed=nav >= REG_T_MIN_EQUITY)
    by_group: dict[str, list[tuple[str, float]]] = {}
    for t, s in _ranked(scores):
        if groups.get(t) and prices.get(t) and prices[t] > 0:
            by_group.setdefault(groups[t], []).append((t, s))
    dm = {}
    for g, members in by_group.items():
        if len(members) < 2:
            continue
        mean = sum(s for _, s in members) / len(members)
        for t, s in members:
            dm[t] = s - mean
    longs = sorted((t for t in dm if dm[t] > 0), key=lambda t: (-dm[t], t))[:k]
    shorts = sorted((t for t in dm if dm[t] < 0), key=lambda t: (dm[t], t))[:k]
    if not longs or not shorts or nav <= 0:
        plan.notes.append("no_long_or_short_leg")
        return plan
    half = gross_pct / 100.0 / 2.0
    wl = {t: half * dm[t] / sum(dm[x] for x in longs) for t in longs}
    ws = {t: half * -dm[t] / sum(-dm[x] for x in shorts) for t in shorts}
    if hedge == "beta":
        if all(betas.get(t) and betas[t] > 0 for t in longs + shorts):
            bl = sum(wl[t] * betas[t] for t in longs)
            bs = sum(ws[t] * betas[t] for t in shorts)
            if bs > 0:
                ws = {t: w * bl / bs for t, w in ws.items()}
        else:
            plan.notes.append("beta_fallback_dollar")
    for t in longs:
        n = int(math.floor(wl[t] * nav / prices[t] + 1e-9))
        if n == 0:
            plan.dropped.append({"ticker": t, "reason": "rounds_to_zero", "side": "LONG",
                                 "one_share_pct": round(100 * prices[t] / nav, 2)})
            continue
        plan.holdings.append(Holding(t, "LONG", n, 100 * n * prices[t] / nav, 100 * wl[t],
                                     scores[t], groups[t]))
    for t in shorts:
        n = int(math.floor(ws[t] * nav / prices[t] + 1e-9))
        if n == 0:
            plan.dropped.append({"ticker": t, "reason": "rounds_to_zero", "side": "SHORT",
                                 "one_share_pct": round(100 * prices[t] / nav, 2)})
            continue
        plan.holdings.append(Holding(t, "SHORT", n, -100 * n * prices[t] / nav, -100 * ws[t],
                                     scores[t], groups[t]))
    return plan
