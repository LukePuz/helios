"""Builds every book under every scorer and grouping, at the live account size
and at each counterfactual size. Pure: the caller supplies verdicts, groups,
betas, closes and the live account value; the result is a list of records
(percent, shares and scores; no dollar amounts).

Each record is one (book, scorer, grouping); its "sizes" map holds the plan
at each size label ("live" and the counterfactual labels). A counterfactual
size changes only the account value; prices, scores and rules are the same,
so the records show what the same strategy would hold at that size.
"""

from __future__ import annotations

from books import neutral, plans, scoring

COUNTERFACTUAL_SIZES = {"2k": 2_000.0, "5k": 5_000.0, "25k": 25_000.0, "100k": 100_000.0}
VERDICT_MAX_AGE_DAYS = 14
BETA_BENCHMARK = "XLK"
BETA_LOOKBACK = 126
PORTFOLIO_N_TARGET = 15
PORTFOLIO_FLOOR_PCT = 3.0
PORTFOLIO_CAP_PCT = 15.0
PORTFOLIO_CASH_BUFFER_PCT = 5.0
RANK_LS_K = 5
BOOK_GROSS_PCT = 100.0


def eligible_scores(verdicts: dict, scorer: str, now=None,
                    max_age_days: float = VERDICT_MAX_AGE_DAYS,
                    exclude: set | None = None) -> dict[str, float]:
    out = {}
    for t, v in (verdicts or {}).items():
        if exclude and t in exclude:
            continue
        if not scoring.fresh(v, max_age_days, now):
            continue
        s = scoring.score(scoring.features(v), scorer)
        if s is not None:
            out[t] = s
    return out


def betas_from_bars(bars: dict[str, list[dict]], benchmark: str = BETA_BENCHMARK,
                    lookback: int = BETA_LOOKBACK) -> dict[str, float | None]:
    bench = bars.get(benchmark) or []
    return {t: neutral.beta(b, bench, lookback=lookback) for t, b in bars.items() if t != benchmark}


def last_closes(bars: dict[str, list[dict]]) -> tuple[dict[str, float], dict[str, str]]:
    prices, dates = {}, {}
    for t, b in bars.items():
        if b and b[-1].get("close") and float(b[-1]["close"]) > 0:
            prices[t] = float(b[-1]["close"])
            dates[t] = str(b[-1]["date"])
    return prices, dates


def build_records(verdicts: dict, groupings: dict[str, dict[str, str]], bars: dict[str, list[dict]],
                  live_nav: float | None, now=None, exclude: set | None = None,
                  sizes: dict[str, float] | None = None) -> list[dict]:
    """groupings: {"gics": {ticker: sub_industry}, "yahoo": {ticker: industry}}.
    exclude: tickers never planned (ETFs). live_nav None: only the
    counterfactual sizes are planned."""
    sizes = dict(COUNTERFACTUAL_SIZES if sizes is None else sizes)
    if live_nav and live_nav > 0:
        sizes = {"live": float(live_nav), **sizes}
    prices, price_dates = last_closes(bars)
    betas = betas_from_bars(bars)
    records = []
    for scorer in scoring.SCORERS:
        scores = eligible_scores(verdicts, scorer, now, exclude=exclude)
        common = {"scorer": scorer, "n_scored": len(scores),
                  "verdict_max_age_days": VERDICT_MAX_AGE_DAYS}
        rec = {**common, "book": "portfolio", "grouping": None,
               "params": {"n_target": PORTFOLIO_N_TARGET, "floor_pct": PORTFOLIO_FLOOR_PCT,
                          "cap_pct": PORTFOLIO_CAP_PCT,
                          "cash_buffer_pct": PORTFOLIO_CASH_BUFFER_PCT},
               "sizes": {}}
        for label, nav in sizes.items():
            rec["sizes"][label] = plans.plan_portfolio(
                scores, prices, nav, n_target=PORTFOLIO_N_TARGET, floor_pct=PORTFOLIO_FLOOR_PCT,
                cap_pct=PORTFOLIO_CAP_PCT, cash_buffer_pct=PORTFOLIO_CASH_BUFFER_PCT,
                groups=groupings.get("yahoo")).to_record()
        records.append(rec)
        for gname, groups in groupings.items():
            for hedge in ("dollar", "beta"):
                rec = {**common, "book": f"pairs_{hedge}", "grouping": gname,
                       "params": {"gross_pct": BOOK_GROSS_PCT, "beta_benchmark": BETA_BENCHMARK,
                                  "beta_lookback": BETA_LOOKBACK}, "sizes": {}}
                for label, nav in sizes.items():
                    rec["sizes"][label] = plans.plan_pairs(
                        scores, prices, groups, betas, nav, gross_pct=BOOK_GROSS_PCT,
                        hedge=hedge).to_record()
                records.append(rec)
                rec = {**common, "book": f"rank_ls_{hedge}", "grouping": gname,
                       "params": {"k": RANK_LS_K, "gross_pct": BOOK_GROSS_PCT,
                                  "beta_benchmark": BETA_BENCHMARK, "beta_lookback": BETA_LOOKBACK},
                       "sizes": {}}
                for label, nav in sizes.items():
                    rec["sizes"][label] = plans.plan_rank_ls(
                        scores, prices, groups, betas, nav, k=RANK_LS_K,
                        gross_pct=BOOK_GROSS_PCT, hedge=hedge).to_record()
                records.append(rec)
    used = sorted({h["ticker"] for r in records for p in r["sizes"].values() for h in p["holdings"]})
    for r in records:
        r["price_dates"] = {t: price_dates.get(t) for t in used if t in price_dates}
        r["betas"] = {t: (round(betas[t], 4) if betas.get(t) is not None else None)
                      for t in used if t in betas}
    return records
